const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const source = fs.readFileSync(path.join(root, 'js/game-app.js'), 'utf8')
    .replace(/\}\)\(\);\s*$/, 'globalThis.classes = {GameEngine, FOOD_DATABASE, sounds, api};})();')
    .replace('const game = new GameEngine(canvas, uiHooks);', 'const game = globalThis.game = new GameEngine(canvas, uiHooks);');
const flush = () => new Promise(resolve => setImmediate(resolve));
const response = (data, ok = true) => ({ ok, json: async () => data });

class Element {
    constructor() {
        this.handlers = {};
        this.children = [];
        this.value = '';
        this.open = false;
        this.classList = { add() {}, remove() {}, toggle() {} };
    }
    addEventListener(name, callback) { (this.handlers[name] ||= []).push(callback); }
    fire(name) { return Promise.all((this.handlers[name] || []).map(callback => callback({}))); }
    append(...children) { this.children.push(...children); }
    appendChild(child) { this.children.push(child); }
    replaceChildren() { this.children = []; }
    setAttribute() {}
    focus() {}
    showModal() { this.open = true; }
    close() { this.open = false; this.fire('close'); }
    querySelectorAll() { return []; }
    getContext() { return { resetTransform() {}, scale() {} }; }
    getBoundingClientRect() { return { left: 0, top: 0, width: 100, height: 100 }; }
}

function harness({ legacy = 161, protocol = 'https:', playerData = {} } = {}) {
    const elements = new Map([...html.matchAll(/id="([^"]+)"/g)].map(match => [match[1], new Element()]));
    const storage = new Map([['health_battle_lifespan_record_v2', String(legacy)]]);
    const player = { id: 1, name: 'Player', category: 'other', category_fa: 'سایر', best_score: 141, is_anonymous: false, ...playerData };
    let ready;
    const env = {
        document: {
            getElementById: id => elements.get(id), createElement: () => new Element(), querySelectorAll: () => [],
            addEventListener: (name, callback) => { if (name === 'DOMContentLoaded') ready = callback; }
        },
        window: { innerWidth: 390, innerHeight: 844, location: { protocol } },
        localStorage: { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value) },
        performance: { now: () => 0 }, setTimeout: () => 1, clearTimeout() {},
        console: { warn() {}, error() {} },
        fetch: async url => {
            assert.equal(url, '/api/me');
            return response({ success: true, player });
        }
    };
    vm.runInNewContext(source, env);
    for (const method of ['loadAssets', 'bindEvents', 'startLoop']) env.classes.GameEngine.prototype[method] = () => {};
    env.classes.sounds.enabled = false;
    ready();
    return { env, elements, storage, player, el: id => elements.get(id) };
}

(async () => {
    const { env, el, storage, player } = harness();
    const { api, FOOD_DATABASE } = env.classes;
    await flush();
    assert.equal(env.game.highScore, 141, 'a stale phone record of 161 is replaced by the server record of 141');
    assert.equal(el('highScoreVal').textContent, '۱۴۱');
    assert.equal(el('startHighScoreVal').textContent, '۱۴۱');
    assert.equal(storage.get('health_battle_lifespan_record_v2'), '161', 'legacy data is ignored, not uploaded or destroyed');

    const healthy = { data: FOOD_DATABASE.healthy[0], x: 10, y: 10 };
    const bad = { data: FOOD_DATABASE.unhealthy[0], x: 10, y: 10 };
    let completeSave, submitted;
    env.fetch = async (url, options) => {
        assert.equal(url, '/api/score');
        submitted = JSON.parse(options.body);
        return new Promise(resolve => { completeSave = resolve; });
    };
    env.game.startGame();
    env.game.score = 160;
    env.game.handleHealthyCut(healthy, 0, {});
    assert.equal(env.game.score, 161);
    assert.equal(env.game.highScore, 141, 'an in-progress peak cannot become a saved record');
    for (let i = 0; i < 5; i++) env.game.handleUnhealthyCut(bad, 0, {});
    assert.equal(submitted.score, 151, 'the submitted score includes all five penalties');
    assert.equal(el('finalHighScoreVal').textContent, '۱۴۱ سال');
    assert.equal(el('newRecordBadge').hidden, true, 'new record waits for server confirmation');
    completeSave(response({ success: true, best_score: 151, is_new_record: true, rank_category: 1 }));
    await flush();
    assert.equal(env.game.highScore, 151);
    assert.equal(player.best_score, 151);
    for (const id of ['highScoreVal', 'startHighScoreVal']) assert.equal(el(id).textContent, '۱۵۱');
    assert.equal(el('finalHighScoreVal').textContent, '۱۵۱ سال');
    assert.equal(el('newRecordBadge').hidden, false);
    assert.match(el('scoreSaveStatus').textContent, /ثبت شد/);

    env.fetch = async () => { throw new Error('offline'); };
    env.game.startGame();
    env.game.score = 172;
    for (let i = 0; i < 5; i++) env.game.handleUnhealthyCut(bad, 0, {});
    await flush();
    assert.equal(env.game.highScore, 151, 'a failed save cannot invent a server record');
    assert.equal(el('finalHighScoreVal').textContent, '۱۵۱ سال');
    assert.equal(el('newRecordBadge').hidden, true);
    assert.match(el('scoreSaveStatus').textContent, /تأیید نشد/);

    env.fetch = async url => {
        assert.equal(url, '/api/register');
        return response({ success: true, player: { ...player, id: 2, name: 'New player', best_score: 0 } });
    };
    el('regFullName').value = 'New player';
    el('regCategory').value = 'other';
    await el('btnSubmitRegister').fire('click');
    assert.equal(env.game.highScore, 0, 'changing players cannot inherit a previous player record');
    assert.equal(el('startHighScoreVal').textContent, '۰');

    const replies = [];
    env.fetch = async () => new Promise(resolve => replies.push(resolve));
    const first = api.submitScore({ score: 180, healthy_cuts: 170, bonus_years: 0 });
    const second = api.submitScore({ score: 200, healthy_cuts: 190, bonus_years: 0 });
    replies[1](response({ success: true, best_score: 200 }));
    await second;
    replies[0](response({ success: true, best_score: 180 }));
    assert.equal(await first, null, 'out-of-order score responses are ignored');
    assert.equal(api.currentUser.best_score, 200);
    const oldAccountRequest = api.submitScore({ score: 210, healthy_cuts: 200, bonus_years: 0 });
    api.currentUser = { id: 3, best_score: 0 };
    replies[2](response({ success: true, best_score: 210 }));
    assert.equal(await oldAccountRequest, null);
    assert.equal(api.currentUser.best_score, 0, 'late responses cannot update a different player');

    const returning = harness({ playerData: {
        category: 'elementary', category_fa: 'انتخاب دوره تحصیلی', requires_group_selection: true, school: 'School', grade_class: '6'
    } });
    await flush();
    assert.equal(returning.el('registerDialog').open, true, 'legacy players are prompted once to choose a new group');
    assert.equal(returning.el('regCategory').value, '', 'the new grade group must not be guessed');
    assert.equal(returning.env.game.highScore, 141);
    await returning.el('btnStartGameDirect').fire('click');
    assert.equal(returning.env.game.state, 'START', 'a legacy player must choose their group before starting');
    await returning.el('btnSubmitRegister').fire('click');
    assert.match(returning.el('registerError').textContent, /دوره تحصیلی/);
    returning.env.fetch = async () => response({ success: true, player: {
        ...returning.player, category: 'primary_second', category_fa: 'دوره دوم ابتدایی', requires_group_selection: false
    } });
    returning.el('regCategory').value = 'primary_second';
    await returning.el('btnSubmitRegister').fire('click');
    assert.equal(returning.env.game.state, 'PLAYING');
    assert.equal(returning.env.game.highScore, 141, 'group confirmation preserves the server record');

    const local = harness({ legacy: 0, protocol: 'file:' });
    await flush();
    local.env.game.startGame();
    local.env.game.score = 160;
    local.env.game.handleHealthyCut(healthy, 0, {});
    assert.equal(local.env.game.highScore, 0);
    for (let i = 0; i < 5; i++) local.env.game.handleUnhealthyCut(bad, 0, {});
    assert.equal(local.env.game.highScore, 151, 'file mode records completed rounds rather than peaks');
    assert.equal(local.storage.get('health_battle_lifespan_record_v2'), '151');
    console.log('Passed: 161/141 stale-cache reconciliation, completed-round records, confirmed result displays, failed saves, account switches, out-of-order replies and offline records.');
})().catch(error => { console.error(error); process.exitCode = 1; });
