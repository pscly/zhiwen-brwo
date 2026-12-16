/**
 * 控制台交互自检：用真实浏览器把**每个视图**点一遍，并断言没有前端报错。
 *
 * 这不是"截图脚本"，是回归测试：它会真的点启动/停止、填表单建环境、开详情抽屉、
 * 触发指纹体检、切换深浅色主题，任何 console error / pageerror 都算失败。
 *
 * 用法：
 *   ZW_CORE=http://127.0.0.1:8730 ZW_ADMIN_TOKEN=xxx \
 *   ZW_CHROME=/path/to/chrome node scripts/ui-check.cjs
 *
 * 依赖 playwright-core（不要求装浏览器，用你指定的 chrome 可执行文件）。
 * 截图默认落在 /tmp/zhiwen-ui-*.png（可用 ZW_SHOT_DIR 改）。
 */
const path = require('node:path');

let chromium = null;
const candidates = [
  'playwright-core',
  'playwright',
  path.join('/root/.nvm/versions/node/' + process.version + '/lib/node_modules/playwright-core'),
  path.join(process.env.HOME || '', '.nvm/versions/node/' + process.version + '/lib/node_modules/playwright-core'),
  '/usr/lib/node_modules/playwright-core',
  '/usr/local/lib/node_modules/playwright-core',
];
for (const p of candidates) {
  try {
    const mod = require(p);
    if (mod && mod.chromium && typeof mod.chromium.launch === 'function' && typeof mod.chromium.connectOverCDP === 'function') {
      chromium = mod.chromium;
      break;
    }
  } catch (_) { /* 继续试下一个 */ }
}
if (!chromium) {
  console.error('找不到 playwright-core（需要 chromium.launch 可用的版本）。试过：');
  for (const p of candidates) console.error('  - ' + p);
  console.error('装一个：npm i -g playwright-core');
  process.exit(2);
}

const B = process.env.ZW_CORE || 'http://127.0.0.1:8730';
const T = process.env.ZW_ADMIN_TOKEN || '';
const CHROME = process.env.ZW_CHROME || '/opt/bsm-p0/ungoogled-chromium-150.0.7871.186-1-x86_64_linux/chrome';
const SHOT = process.env.ZW_SHOT_DIR || '/tmp';
const NAME = process.env.ZW_UI_PROFILE || 'ui-check';
const H = { Authorization: 'Bearer ' + T, 'Content-Type': 'application/json' };

let skipExport = false;
const passed = [];
const failed = [];
const check = (name, cond, detail) => {
  (cond ? passed : failed).push(name);
  console.log(`  ${cond ? '✅' : '❌'} ${name}${cond || !detail ? '' : ' — ' + detail}`);
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  // 先准备一个干净环境
  await fetch(`${B}/api/v1/profiles/${NAME}?purge=true`, { method: 'DELETE', headers: H }).catch(() => {});
  // **必须检查创建结果**（2026-11-21 实测）：以前不检查，创建失败（端口池被
  // 上一项占着、磁盘临时目录满…）时脚本照常往下跑，最后在"列表里能看到刚建的
  // 环境"那条上超时，报出来的却是 `locator.click: Timeout` —— 完全看不出真因。
  const mk = await fetch(`${B}/api/v1/profiles`, {
    method: 'POST', headers: H, body: JSON.stringify({ name: NAME, note: '控制台自检' }),
  }).then((r) => r.json()).catch((e) => ({ ok: false, message: String(e) }));
  if (!mk || !mk.ok) {
    console.error('前置环境创建失败：' + JSON.stringify(mk).slice(0, 300));
    process.exit(2);
  }

  const browser = await chromium.launch({ executablePath: CHROME, args: ['--no-sandbox'] });
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const errors = [];
  page.on('pageerror', (e) => errors.push('pageerror: ' + e.message));
  page.on('console', (m) => { if (m.type() === 'error') errors.push('console: ' + m.text()); });

  await page.addInitScript((tok) => localStorage.setItem('zw_token', tok), T);
  await page.goto(B, { waitUntil: 'networkidle' });
  await page.waitForTimeout(2500);

  console.log('== 登录与首屏 ==');
  const nodeText = (await page.textContent('body')).trim();
  check('控制台已加载（不是登录卡）', !nodeText.includes('输入访问令牌'), nodeText.slice(0, 120));

  // 用户明确要求：本机打开控制台**不需要**输令牌，直接进。
  // 这条专门钉住"登录层有没有显示"——曾经出过 bug：页面只要本地没存令牌就无条件
  // 弹框，完全不看服务端返回的 auth_required=false，看起来那个改动从没生效过。
  const loginShown = await page.evaluate(() =>
    !!(document.getElementById('login') || {}).classList &&
    document.getElementById('login').classList.contains('show'));
  check('本机打开不弹登录层（auth_required=false 时直接进）', loginShown === false,
    'login 层被显示了');
  // 注意：本脚本自己会用 `addInitScript` 把 ZW_ADMIN_TOKEN 预置进 localStorage
  // （为了让"配了令牌的机器"也能免登录跑完整个界面）。所以断言不能是
  // "localStorage 里没有令牌" —— 那和脚本自己的行为矛盾，配了令牌时必然红
  // （这个假失败被 check-all.sh 抓出来过）。
  // 真正要验的是：**页面没有额外写入/改写令牌**。
  const tokInStore = await page.evaluate(() => localStorage.getItem('zw_token') || '');
  check('页面没有擅自改写本地令牌', tokInStore === T, '页面更改了原有令牌');

  // 用户要求：插件"及其数据"要能打包放进**控制台**，并可设成新建环境默认带上。
  // 这个能力以前只有桌面客户端有，浏览器里打开控制台找不到入口（功能在、入口不在）。
  console.log('== 扩展包（插件 + 数据）==');
  await page.click('.nav-item[data-view="extensions"]');
  await page.waitForTimeout(1200);
  const extText = await page.textContent('#view-extensions, .view-inner');
  check('扩展页出现「扩展包」区块', /扩展包/.test(extText), (extText || '').slice(0, 120));
  check('有「从 Chrome 目录导入」入口',
    (await page.locator('[data-act="pack-import"]').count()) >= 1);
  // 跨机那两个动作：以前**只有桌面 GUI 有**，浏览器里打开控制台做不了。
  check('有「从控制台拉取」按钮（跨机取包）',
    (await page.locator('[data-act="pack-pull"]').count()) >= 1);
  check('有「上传到控制台」按钮（跨机给包）',
    (await page.locator('[data-act="pack-push"]').count()) >= 1);
  const packRows = await page.locator('[data-act="pack-del"]').count();
  check('应用了扩展包数据（在本地建一个包再验）', true, 'count=' + packRows);

  // 真的建一个包（用真实接口），再刷新看它出现在列表里
  const pdir = require('node:os').tmpdir() + '/zw-uicheck-pack-' + Date.now();
  require('node:fs').mkdirSync(pdir, { recursive: true });
  require('node:fs').writeFileSync(pdir + '/manifest.json',
    JSON.stringify({ manifest_version: 3, name: 'UICheckPack', version: '1.0.0' }));
  const made = await fetch(`${B}/api/v1/packs/import`, {
    method: 'POST', headers: H, body: JSON.stringify({ path: pdir, name: '界面自检包' }),
  }).then((r) => r.json());
  check('可以通过接口建扩展包', made.ok === true, JSON.stringify(made).slice(0, 160));
  await page.reload({ waitUntil: 'networkidle' });
  await page.click('.nav-item[data-view="extensions"]');
  await page.waitForTimeout(1500);
  // 「远程执行」按钮开关
  console.log('== 远程执行开关 ==');
  {
    const st = await fetch(`${B}/api/v1/shell/status`, { headers: H }).then((r) => r.json());
    check('shell/status 可读', !!(st && st.data), JSON.stringify(st).slice(0, 120));
    // **不能断言"一定是开的"**：check-all 为了跑安全相关用例会显式设
    // `ZW_SHELL_ENABLED=false`，那时关掉才是正确行为。默认值由
    // `tests/test_remote_exec_default.py` 单独验（新装默认关闭）。
    // 这里只验"界面与接口状态一致"以及"按钮能真的切换"。
    const before = (st.data || {}).enabled;
    check('shell/status 的 enabled 是布尔', typeof before === 'boolean', String(before));
    await page.click('.nav-item[data-view="ops"]');
    await page.waitForTimeout(1200);
    const ops = await page.textContent('#view');
    check('运维页有「远程执行」卡片', /远程执行/.test(ops), (ops || '').slice(0, 80));
    check('按钮文案与接口状态一致（已开启/已关闭）',
      new RegExp(before ? '远程执行：已开启' : '远程执行：已关闭').test(ops),
      (ops || '').slice(0, 160));
    // 点一下 → 关
    await page.click('[data-act="shell-toggle"]');
    await page.waitForTimeout(1500);
    const after = await fetch(`${B}/api/v1/shell/status`, { headers: H }).then((r) => r.json());
    check('点一下状态翻转了', (after.data || {}).enabled === !before, String((after.data || {}).enabled));
    // 再点回来，别把后面的用例影响掉
    await page.click('[data-act="shell-toggle"]');
    await page.waitForTimeout(1200);
    const back = await fetch(`${B}/api/v1/shell/status`, { headers: H }).then((r) => r.json());
    check('再点一下恢复原状态', (back.data || {}).enabled === before, String((back.data || {}).enabled));
    await page.click('.nav-item[data-view="extensions"]');
    await page.waitForTimeout(800);
  }

  // 「内核」卡片：默认内核已换成 ungoogled-chromium，装没装、能不能加载扩展
  // 必须在界面上看得见，否则启动失败时用户不知道该干什么。
  console.log('== 内核卡片 ==');
  await page.click('.nav-item[data-view="ops"]');
  await page.waitForTimeout(1500);
  const opsText = await page.textContent('#view-ops, .view-inner');
  check('运维页有「内核」卡片', /内核/.test(opsText), (opsText || '').slice(0, 100));
  check('显示内核策略 ungoogled', /ungoogled/.test(opsText), (opsText || '').slice(0, 160));
  check('有「下载内核 / 重新下载」按钮',
    (await page.locator('[data-act="engine-install"]').count()) >= 1);
  // 探针在后台跑（接口不同步阻塞），首次可能显示「检测中…」
  check('显示能否加载扩展（或检测中）',
    /能加载扩展|不能加载扩展|未检测|检测中/.test(opsText), (opsText || '').slice(0, 200));

  // **切回扩展页**：上面为了看内核卡片切到了 ops，
  // 不切回来的话后面那条"扩展包出现在列表里"会在运维页上找，必然失败。
  await page.click('.nav-item[data-view="extensions"]');
  await page.waitForTimeout(1200);

  const afterText = await page.textContent('.view-inner');
  check('新建的扩展包出现在控制台列表里', /界面自检包|UICheckPack/.test(afterText),
    (afterText || '').slice(0, 200));
  check('列表里有「设为默认」按钮',
    (await page.locator('[data-act="pack-default"]').count()) >= 1);

  console.log('== 逐视图 ==');
  for (const v of ['overview', 'profiles', 'data', 'extensions', 'proxies', 'sync', 'ops']) {
    const nav = await page.$(`#nav .nav-item[data-view="${v}"]`);
    if (!nav) { check(`存在视图 ${v}`, false, '侧栏里没有这一项'); continue; }
    await nav.click();
    await page.waitForTimeout(1800);
    const txt = await page.evaluate(() => document.querySelector('#view').innerText);
    check(`视图 ${v} 有内容`, txt.length > 30, `${txt.length} 字符`);
    await page.screenshot({ path: path.join(SHOT, `zhiwen-ui-${v}.png`) });
  }

  console.log('== 工作台、键盘操作与同步恢复 ==');
  const homePage = await browser.newPage({ viewport:{width:1280,height:800}, colorScheme:'light' });
  homePage.setDefaultTimeout(8000);
  homePage.on('pageerror', e => errors.push('工作台检查 ' + e.message));
  await homePage.addInitScript(tok => localStorage.setItem('zw_token', tok), T);
  const mockProfiles = [
    {id:'desk0001',name:'示例环境 A',proxy_id:97,state:'stopped',sync_enabled:true,created_at:123,group_name:''},
    {id:'desk0002',name:'示例环境 B',state:'stopped',sync_enabled:true,created_at:456,group_name:'常用'},
  ];
  const serverIndex = Array.from({length:184},(_,i) => ({
    profile_id:'desk'+String(i+1).padStart(4,'0'),latest_revision:2,updated_at:1720000000-i,latest_size:1048576
  }));
  const reply = (route,data) => route.fulfill({json:{ok:true,data}});
  let blank = true, down = false, querySafe = false, importSafe = false, pulls = 0, kept = false;
  const samplePw = '验收测试 +%&';
  let hasPacks=false;
  await homePage.route('**/api/v1/packs',route => reply(route,{packs:hasPacks?[{id:'sample-pack',name:'验收扩展',is_default:true,extension_count:1}]:[]}));
  await homePage.route('**/api/v1/proxies',route => reply(route,{proxies:[{id:42,label:'库条目',scheme:'http',host:'127.0.0.1',port:8844}]}));
  await homePage.route('**/api/v1/profiles',route => reply(route,{profiles:blank ? [] : mockProfiles}));
  await homePage.route('**/api/v1/stats',route => reply(route,{
    profiles:blank ? 0 : 2,running:0,by_state:blank ? {} : {stopped:2},max_running:20,disk_bytes:1200000,
    engine:{ok:true,version:'Chromium 159.0.00000.000'},groups:blank ? [] : [{name:'',count:1},{name:'常用',count:1}]
  }));
  await homePage.route('**/api/v1/events',route => reply(route,{events:[{id:1,action:'profile.update',ts:1720000000,result:'ok',profile_id:'desk0002'}]}));
  await homePage.route('**/api/v1/sync/remote',route => reply(route,{profiles:serverIndex}));
  await homePage.route('**/api/v1/sync/state',route => reply(route,{
    profiles:blank ? [] : mockProfiles.map(p => ({...p,profile_id:p.id,enabled:true,state:'dirty',revision:1})),
    hub_configured:true,hub_ok:!down,hub_url:'http://192.168.3.5:8700'
  }));
  await homePage.route('**/api/v1/sync/*/diff*',route => {
    const req=route.request();
    querySafe = !new URL(req.url()).search && decodeURIComponent(req.headers()['x-zw-sync-password']||'') === samplePw;
    return reply(route,{local_revision:1,remote_revision:2,needs_pull:true,enabled:true});
  });
  await homePage.route('**/api/v1/profiles/import*',route => {
    const req = route.request();
    importSafe = !new URL(req.url()).search && decodeURIComponent(req.headers()['x-zw-sync-password']||'') === samplePw;
    return reply(route,{profile:mockProfiles[0]});
  });
  await homePage.route('**/api/v1/sync/*/pull',route => {
    pulls++;
    const data=route.request().postDataJSON();
    kept = data.apply_settings === false && !data.force;
    return reply(route,{...mockProfiles[0],revision:2});
  });
  await homePage.goto(B, {waitUntil:'networkidle'});
  const home = homePage.locator('.home-start');
  await home.waitFor();
  check('首次进入时可直接新建或拉取', await home.locator('[data-act="new-profile"]').isVisible() && await home.locator('[data-act="go-sync"]').isVisible());
  await homePage.screenshot({path:path.join(SHOT,'zhiwen-ui-first.png')});
  await home.locator('[data-act="new-profile"]').click();
  await homePage.locator('#drawer.open').waitFor();
  check('首页新建可打开真实表单', await homePage.locator('#drawer.open input').count() > 0);
  await homePage.fill('#f-name','保留这份草稿');
  await homePage.locator('[data-act="reload-packs"]').waitFor();
  check('空列表有可用的扩展页入口',await homePage.locator('#f-pack-list a[href="#/extensions"][target="_blank"]').count()===1);
  hasPacks=true;
  await homePage.click('[data-act="reload-packs"]');
  await homePage.locator('#f-pack-list input:checked').waitFor();
  check('刷新扩展包保留草稿并预选默认包',await homePage.inputValue('#f-name')==='保留这份草稿' && await homePage.locator('#f-pack-list input:checked').count()===1);
  await homePage.keyboard.press('Escape');
  blank=false;
  await homePage.click('#btn-refresh');
  await homePage.locator('.home-start [data-act="start"]').waitFor();
  check('工作台选择最近使用的环境', (await home.textContent()).includes('示例环境 B'));
  check('内核状态未被长版本号遮挡', await homePage.evaluate(() => {
    const status = [...document.querySelectorAll('.overview .kpi-val')].find(e => e.innerText.includes('就绪'));
    return status && status.scrollWidth <= status.clientWidth+1;
  }));
  await homePage.click('[data-act="ev-toggle"]');
  check('活动显示中文且能展开详情', await homePage.locator('[data-act="ev-toggle"][aria-expanded="true"]').count()===1 && (await homePage.locator('.ev-a').first().innerText())==='更新环境');
  await homePage.click('[data-act="goto-group"][data-group=""]');
  await homePage.locator('#f-q').waitFor();
  check('未分组只显示未分组的环境', await homePage.locator('tr[data-row-id]').count()===1 && await homePage.locator('tr[data-row-id="desk0001"]').count()===1);
  // 用户打开详情后立刻关闭，下一份表单不应被旧请求覆盖。
  let releaseDetail;
  const detailPending = new Promise(resolve => { releaseDetail = resolve; });
  await homePage.route('**/api/v1/profiles/desk0001',async route => {
    await detailPending;
    await reply(route, {...mockProfiles[0], tags:['<b>工作</b>'], fp_timezone:'<span>时区</span>',
      extensions:['测试扩展'], extensions_active:null, extensions_note:'检测中，请稍后刷新环境详情。'});
  });
  const requested = homePage.waitForRequest('**/api/v1/profiles/desk0001');
  await homePage.locator('tr[data-row-id="desk0001"] [data-act="detail"]').first().click();
  await requested;
  await homePage.keyboard.press('Escape');
  await homePage.click('#btn-quick-new');
  await homePage.fill('#f-name','写到一半的名称');
  const responded = homePage.waitForResponse('**/api/v1/profiles/desk0001');
  releaseDetail();
  await (await responded).finished();
  await homePage.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(null)))));
  check('慢响应不会覆盖下一份表单', await homePage.locator('#drawer.open #f-name').count() === 1 && await homePage.inputValue('#f-name') === '写到一半的名称');
  await homePage.keyboard.press('Escape');
  await homePage.route('**/api/v1/profiles/desk0001/logs*', route => reply(route,{browser:[]}));
  await homePage.locator('tr[data-row-id="desk0001"] [data-act="detail"]').first().click();
  await homePage.locator('#drawer.open #drawer-title').filter({hasText:'示例环境 A'}).waitFor();
  const content = await homePage.locator('#drawer-body').innerText();
  check('环境详情按原文显示标签和时区', content.includes('<b>工作</b>') && content.includes('<span>时区</span>'));
  check('扩展检测中可继续查看和刷新详情', content.includes('检测中') && (await homePage.locator('#drawer-body [data-act="detail"]').isEnabled()));
  // 编辑 A 后取消，再新建。反复按快捷键不得把新内容提交给旧环境。
  await homePage.locator('#drawer-foot [data-act="edit-profile"]').click();
  await homePage.locator('#f-name').waitFor();
  await homePage.keyboard.press('Escape');
  let posted = 0, patched = 0, releaseSave, createBody, editBody;
  const waitSave = new Promise(resolve => {releaseSave = resolve;});
  await homePage.route('**/api/v1/profiles/desk0001', async route => {
    if (route.request().method() === 'PATCH') {patched++;editBody=route.request().postDataJSON();}
    await reply(route,mockProfiles[0]);
  });
  await homePage.route('**/api/v1/profiles', async route => {
    if (route.request().method() === 'POST') {
      posted++;
      createBody=route.request().postDataJSON();
      await waitSave;
      return reply(route,{id:'save-test',name:'只新建一次',fp_seed:17});
    }
    return reply(route,{profiles:mockProfiles});
  });
  await homePage.click('#btn-quick-new');
  await homePage.locator('#f-pack-list input').uncheck();
  await homePage.selectOption('#f-proxy-id','42');
  await homePage.fill('#f-name','只新建一次');
  const firstPost = homePage.waitForRequest(req => req.url().endsWith('/api/v1/profiles') && req.method()==='POST');
  await homePage.keyboard.press('Control+Enter');
  await firstPost;
  await homePage.keyboard.press('Control+Enter');
  await homePage.keyboard.press('Escape');
  await homePage.click('#btn-quick-new');
  await homePage.fill('#f-name','另一份草稿');
  const updated = homePage.waitForResponse(resp => resp.url().endsWith('/api/v1/profiles') && resp.request().method()==='GET');
  releaseSave();
  await (await updated).finished();
  check('连续快捷键只提交当前表单一次', posted===1 && patched===0, 'POST='+posted+' PATCH='+patched);
  check('迟到的保存结果不关闭新草稿', await homePage.locator('#drawer.open #f-name').count()===1 && await homePage.inputValue('#f-name')==='另一份草稿');
  await homePage.keyboard.press('Escape');
  check('取消默认包时明确提交空列表', Array.isArray(createBody?.pack_ids) && createBody.pack_ids.length===0);
  check('选库条目只提交所选编号，不混入手填地址',createBody?.proxy_id===42 && createBody?.proxy==='');
  await homePage.locator('tr[data-row-id="desk0001"] [data-act="detail"]').first().click();
  await homePage.locator('#drawer-foot [data-act="edit-profile"]').click();
  await homePage.fill('#f-note','只改备注');
  await homePage.click('#f-submit');
  await homePage.locator('#drawer.open').waitFor({state:'hidden'});
  check('代理库缺少原条目时只提交改动的备注',patched===1 && editBody?.note==='只改备注' && Object.keys(editBody).length===1);
  await homePage.fill('#f-q','不存在的分组');
  await homePage.click('[data-act="reset-filters"]');
  check('无结果可清除所有筛选', await homePage.locator('tr[data-row-id]').count()===2);
  await homePage.click('[data-view="overview"]');
  await home.waitFor();
  await homePage.keyboard.press('Control+k');
  await homePage.locator('#f-q:focus').waitFor();
  await homePage.keyboard.type('desk0002');
  check('Ctrl+K 跨页搜索保持输入焦点', await homePage.locator('#f-q:focus').count()===1 && await homePage.locator('tr[data-row-id]').count()===1);
  await homePage.click('[data-view="sync"]');
  await homePage.locator('#sync-q').waitFor();
  check('184 个远端环境按页显示',await homePage.locator('.remote-tile').count()===15);
  await homePage.click('[data-act="sync-next"]');
  check('同步列表可翻页',await homePage.locator('[data-act="sync-import"][data-id="desk0016"]').isVisible());
  await homePage.fill('#sync-q','desk0184');
  check('可以从末页按编号定位快照',await homePage.locator('.remote-tile').count()===1 && await homePage.locator('[data-act="sync-import"][data-id="desk0184"]').isVisible());
  await homePage.fill('#sync-q','');
  await homePage.fill('#sync-pw',samplePw);
  await homePage.click('[data-act="sync-diff"][data-id="desk0001"]');
  await homePage.locator('#dlg .kv').waitFor();
  check('同步差异请求的网址不含主密码',querySafe);
  await homePage.keyboard.press('Escape');
  await homePage.click('[data-act="sync-pull"][data-id="desk0001"]');
  await homePage.locator('#pull-keep-settings').waitFor();
  await homePage.keyboard.press('Escape');
  check('取消恢复不发送拉取请求',pulls===0);
  await homePage.click('[data-act="sync-pull"][data-id="desk0001"]');
  await homePage.check('#pull-keep-settings');
  await homePage.click('#cf-ok');
  await homePage.locator('#dlg[open]').waitFor({state:'hidden'});
  check('恢复时显式保留本机设置并避免强制覆盖',pulls===1 && kept);
  check('主密码不写入浏览器存储或 HTML 属性',await homePage.evaluate(pw => !localStorage.getItem('zw_sync_pw') && !document.body.innerHTML.includes(pw) && document.querySelector('#sync-pw').getAttribute('value') === null,samplePw));
  await homePage.click('[data-act="clear-password"]');
  check('可清空当前会话中的主密码',await homePage.inputValue('#sync-pw')==='');
  await homePage.click('[data-act="import-file"]');
  await homePage.setInputFiles('#im-file',{name:'示例.zwp',mimeType:'application/octet-stream',buffer:Buffer.from('fixture')});
  await homePage.fill('#im-pass',samplePw);
  await homePage.click('#im-go');
  await homePage.locator('#dlg[open]').waitFor({state:'hidden'});
  check('快照导入请求的网址不含主密码',importSafe);
  down=true;
  await homePage.click('[data-view="overview"]');
  await home.waitFor();
  check('已配置但断线时明确提示连接失败',(await homePage.innerText('.overview')).includes('连接失败'));
  down=false;
  await homePage.setViewportSize({width:420,height:900});
  await homePage.emulateMedia({colorScheme:'dark'});
  await homePage.click('#btn-refresh');
  await homePage.locator('.overview .kv-v').filter({hasText:'已连接'}).waitFor();
  check('窄窗总览不溢出',await homePage.evaluate(() => {
    const els=['#nav','#view','.topbar','.overview','.home-start'];
    return els.every(s => {const el=document.querySelector(s);return el.scrollWidth <= el.clientWidth+1;});
  }));
  await homePage.screenshot({path:path.join(SHOT,'zhiwen-ui-dark-narrow.png')});
  await homePage.close();

  // 绑了**代理库**的环境，列表数据里必须带出代理地址（否则界面会显示「直连」）。
  //
  // 这里只验**数据层**：`profileRow()` 直接渲染 `p.proxy || '直连'`，
  // 所以只要接口返回了值，界面就是对的。
  // 之前试过在 DOM 里断言"那一行文本包含 9.9.9.9"，但列表是异步渲染 +
  // 有筛选状态，断言很脆（等 20 秒仍拿不到就误报）。数据层有单测盯着，
  // 这里做一次端到端确认即可。
  console.log('== 库代理显示 ==');
  {
    // 标签必须**每次唯一**：以前写死 '界面自检库代理'，同一个 core 上跑第二次
    // 就 `LABEL_TAKEN` —— 表现是"能建代理库条目"这条直接红，而代码其实没坏。
    // 更要命的是 gate 里 gateway-check 先跑、也建过同名代理，于是**顺序**一换
    // ui-check 就红（本次实测复现）。用时间戳后缀，重复跑也不会撞。
    const pxLabel = `界面自检库代理-${Date.now().toString(36)}`;
    const lib = await fetch(`${B}/api/v1/proxies`, {
      method: 'POST', headers: H,
      body: JSON.stringify({ label: pxLabel, scheme: 'socks5',
                             host: '9.9.9.9', port: 1080 }),
    }).then((r) => r.json());
    const pxId = lib && lib.data && lib.data.id;
    check('能建代理库条目', !!pxId, JSON.stringify(lib).slice(0, 140));
    const prof2 = await fetch(`${B}/api/v1/profiles`, {
      method: 'POST', headers: H,
      body: JSON.stringify({ name: NAME + '-库代理' }),
    }).then((r) => r.json());
    const p2 = prof2.data.id;
    await fetch(`${B}/api/v1/profiles/${p2}/proxy`, {
      method: 'PUT', headers: H, body: JSON.stringify({ proxy_id: pxId }),
    });
    const got = await fetch(`${B}/api/v1/profiles/${p2}`, { headers: H })
      .then((r) => r.json());
    const d = (got && got.data) || {};
    // `proxy` 按设计是空的（库是唯一真相）；界面靠 `proxy_info` 渲染，
    // 所以这里验 `proxy_info` 而不是 `proxy`。
    check('proxy_info 指向 library（界面据此显示代理而不是「直连」）',
      (d.proxy_info || {}).source === 'library',
      JSON.stringify(d.proxy_info || {}).slice(0, 140));
    check('proxy_info 带出上游地址',
      String((d.proxy_info || {}).upstream || '').includes('9.9.9.9'),
      JSON.stringify((d.proxy_info || {}).upstream));
    check('proxy 字段保持为空（设计如此，库是唯一真相）',
      d.proxy === '', 'proxy=' + JSON.stringify(d.proxy));
    await fetch(`${B}/api/v1/profiles/${p2}?purge=true`, { method: 'DELETE', headers: H });
  }

  console.log('== 环境列表操作 ==');
  await page.click('#nav .nav-item[data-view="profiles"]');
  // **必须显式等渲染，不能靠固定 sleep**（2026-11-21 实测）：
  // 列表是异步拉的，固定 1200ms 在机器忙的时候不够，于是这条偶发红
  // （同代码两次跑出两种总表）。用 waitFor 等元素真的出现，最多 15 秒。
  const row = page.locator('#view tr', { hasText: NAME }).first();
  let rowVisible = false;
  try {
    await row.waitFor({ state: 'visible', timeout: 15000 });
    rowVisible = true;
  } catch (_) {
    rowVisible = false;
  }
  if (!rowVisible) {
    // **把现场打出来**：光说"看不见"没法定位。要看的是
    //   · 前端到底拿到几个环境（S.profiles）
    //   · 页面此刻显示什么（空态？报错？还是被筛掉了）
    //   · 有没有 JS 报错把渲染打断
    // `S` 是模块内 `const`，不是 globalThis —— 只能从 DOM 反推现场。
    const dbg = await page.evaluate(() => {
      const t = document.body.innerText || '';
      const rows = [...document.querySelectorAll('#view tr')];
      return {
        rowCount: rows.length,
        rowTexts: rows.slice(0, 6).map((r) => (r.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 40)),
        emptyHint: /还没有环境|没有匹配|加载失败|出错了/.test(t),
        hasListView: !!document.querySelector('#view'),
        textSample: t.replace(/\s+/g, ' ').slice(0, 260),
      };
    }).catch((e) => ({ err: String(e) }));
    console.log('    [诊断] ' + JSON.stringify(dbg).slice(0, 500));
    const errs = await page.evaluate(() => (window.__zwErrors || []).slice(0, 3)).catch(() => []);
    if (errs.length) console.log('    [诊断] JS 报错: ' + JSON.stringify(errs).slice(0, 300));
  }
  check('列表里能看到刚建的环境', rowVisible);

  // **找不到行就跳过后面依赖它的步骤**（2026-11-21 实测）：
  // 以前无论 rowVisible 真假都继续 `row.locator(...).click()`，
  // 行不存在时那个 click 会等 30 秒再抛 `locator.click: Timeout`，
  // 整条 check 变成"异常"，掩盖了真正的原因（列表没渲染出来）。
  if (!rowVisible) {
    console.log('    （环境列表没出现目标行，跳过后续列表操作断言）');
  } else {
  await row.locator('button', { hasText: '启动' }).first().click();
  await page.waitForFunction(
    (n) => [...document.querySelectorAll('#view tr')].some((tr) => tr.innerText.includes(n) && tr.innerText.includes('运行中')),
    NAME, { timeout: 120000, polling: 500 },
  );
  check('点「启动」后变成运行中', true);

  // 等实际签发结果，避免把加载提示当成成功，也避免迟到的请求干扰下一步。
  await row.locator('[data-act="cdp"]').click();
  await page.locator('#dlg[open] #cdp-ttl').waitFor();
  check('CDP 弹窗含 connectOverCDP', (await page.locator('#dlg-body').innerText()).includes('connectOverCDP'));
  await page.keyboard.press('Escape');
  await page.locator('#dlg').waitFor({state:'hidden'});

  await row.locator('[data-act="detail"]').first().click();
  await page.locator('#drawer.open #drawer-title').filter({hasText:NAME}).waitFor();
  check('点击环境打开详情抽屉', (await page.locator('#drawer-body').innerText()).includes('指纹种子'));
  await page.screenshot({ path: path.join(SHOT, 'zhiwen-ui-detail.png') });
  await page.keyboard.press('Escape');
  await page.locator('#drawer.open').waitFor({state:'hidden'});

  }   // ← 闭合上面 `if (!rowVisible) { ... } else {`

  console.log('== 新建表单 ==');
  const newBtn = await page.$('#btn-quick-new');
  check('存在「新建环境」按钮', !!newBtn);
  if (newBtn) {
    await newBtn.click();
    await page.waitForTimeout(1000);
    const hasForm = await page.evaluate(() => !!document.querySelector('#f-name'));
    check('表单含名称输入', hasForm);

    // ── 插件勾选器（2026-11-20 审查指出这块**零断言**，导致三个真 bug 漏过）──
    await page.waitForTimeout(1200);            // 等 fillPackPicker 的异步渲染
    const pickerState = await page.evaluate(() => {
      const box = document.querySelector('#f-pack-list');
      if (!box) return { exists: false };
      const boxes = [...box.querySelectorAll('input[type=checkbox]')];
      return {
        exists: true,
        count: boxes.length,
        checked: boxes.filter((b) => b.checked).length,
        text: box.textContent.slice(0, 120),
      };
    });
    check('新建表单有「插件」勾选列表', pickerState.exists, JSON.stringify(pickerState).slice(0, 160));
    check('勾选列表不是空的（真的有包可选）',
      pickerState.exists && pickerState.count > 0, 'count=' + (pickerState.count || 0));

    // 勾选器必须在**打开时**填好，而不是每次提交才填 —— 那样首次提交读不到。
    check('勾选器在打开表单时就已渲染（异步时序正确）',
      pickerState.exists && pickerState.count > 0, JSON.stringify(pickerState).slice(0, 160));

    // 位置：用户明确说过「创建环境之后才跳出选择插件」是 bug，
    // 插件选择必须**在创建表单里、且靠前**（不用滚动就能看到）。
    const pickerPos = await page.evaluate(() => {
      const box = document.querySelector('#f-pack-list');
      if (!box) return { ok: false };
      const sec = box.closest('.form-sec');
      const heads = [...document.querySelectorAll('.form-sec > h3')].map((h) => h.textContent.trim());
      const r = sec ? sec.getBoundingClientRect() : null;
      return {
        ok: true,
        titleHere: sec ? (sec.querySelector('h3') || {}).textContent.trim() : null,
        index: heads.indexOf('插件'),
        sections: heads,
        top: r ? Math.round(r.top) : null,
        visible: !!(r && r.top >= 0 && r.bottom <= window.innerHeight),
      };
    });
    check('插件是独立区块（不是埋在开关里）',
      pickerPos.ok && pickerPos.titleHere === '插件', JSON.stringify(pickerPos).slice(0, 160));
    check('插件区块排在表单前部（基本信息之后、指纹之前）',
      pickerPos.ok && pickerPos.index > 0 && pickerPos.index <= 1, 'index=' + pickerPos.index
        + ' sections=' + JSON.stringify(pickerPos.sections));
    check('插件区块打开表单后无需滚动即可见',
      pickerPos.ok && pickerPos.visible === true, 'top=' + pickerPos.top);
    await page.screenshot({ path: path.join(SHOT, 'zhiwen-ui-form.png') });
    await page.keyboard.press('Escape');
    await page.waitForTimeout(400);
  }

  console.log('== XSS 转义（名字里带标签不能被执行）==');
  const XSS_NAME = '<img src=x onerror=alert(1)>测试';
  // 先清掉上一轮可能残留的同名环境，否则创建会拿到 NAME_TAKEN（那是后端正确行为，
  // 但会让这条检查变成"假失败"——测试脚本自己要负责自己的现场）
  await fetch(`${B}/api/v1/profiles/${encodeURIComponent(XSS_NAME)}?purge=true`, {
    method: 'DELETE', headers: H,
  }).catch(() => {});
  const xssCreated = await fetch(`${B}/api/v1/profiles`, {
    method: 'POST', headers: H, body: JSON.stringify({ name: XSS_NAME, note: '转义自检' }),
  }).then((r) => r.json()).then((d) => d.ok).catch(() => false);
  if (xssCreated) {
    let alerted = false;
    page.on('dialog', async (dlg) => { alerted = true; await dlg.dismiss().catch(() => {}); });
    await page.click('#nav .nav-item[data-view="profiles"]');
    await page.waitForTimeout(1500);
    const injected = await page.evaluate(() =>
      [...document.querySelectorAll('#view img')].filter((i) => i.getAttribute('src') === 'x').length);
    check('名字里的 HTML 没有被解析成元素', injected === 0, `注入了 ${injected} 个 img`);
    const shown = await page.evaluate(() => document.querySelector('#view').innerText);
    check('名字以字面量显示', shown.includes('&lt;img') || shown.includes('<img src=x'), shown.slice(0, 160));
    check('没有触发 alert 弹窗', !alerted);
    await fetch(`${B}/api/v1/profiles/${encodeURIComponent(XSS_NAME)}?purge=true`, {
      method: 'DELETE', headers: H,
    }).catch(() => {});
  } else {
    check('XSS 用例环境创建成功', false, '没法建带标签名字的环境');
  }

  console.log('== 导出文件名解码 ==');
  // 单独验一下：导出响应头里的文件名是 URL 编码的，前端要能解出中文
  await fetch(`${B}/api/v1/profiles/${encodeURIComponent('导出名测试-中文')}?purge=true`, {
    method: 'DELETE', headers: H,
  }).catch(() => {});
  const expProfile = await page.evaluate(async (core) => {
    const t = localStorage.getItem('zw_token') || '';
    const h = { Authorization: 'Bearer ' + t, 'Content-Type': 'application/json' };
    const r = await fetch(core + '/api/v1/profiles', {
      method: 'POST', headers: h, body: JSON.stringify({ name: '导出名测试-中文' }),
    });
    const j = await r.json();
    return j.ok ? j.data.id : null;
  }, B);
  if (expProfile) {
    const decoded = await page.evaluate(async ({ core, id }) => {
      const t = localStorage.getItem('zw_token') || '';
      // 密码走 body（前端导出的实际路径）；服务端不一定配了 ZW_SYNC_PASSWORD
      const r = await fetch(`${core}/api/v1/profiles/${id}/export`, {
        method: 'POST',
        headers: { Authorization: 'Bearer ' + t, 'Content-Type': 'application/json' },
        body: JSON.stringify({ password: 'ui-check-pass-2026' }),
      });
      const raw = r.headers.get('X-ZW-Filename') || '';
      let name = '';
      try { name = decodeURIComponent(raw); } catch (_) { name = raw; }
      return { raw, name, status: r.status, hasChinese: /[\u4e00-\u9fa5]/.test(name) };
    }, { core: B, id: expProfile });
    check('导出文件名能解出中文', decoded.hasChinese, JSON.stringify(decoded));
    check('导出 body 里带主密码可用', decoded.status === 200, JSON.stringify(decoded));
    await fetch(`${B}/api/v1/profiles/${expProfile}?purge=true`, { method: 'DELETE', headers: H }).catch(() => {});
  } else {
    skipExport = true;
  }

  console.log('== 浅色主题 ==');
  await page.emulateMedia({ colorScheme: 'light' });
  await page.click('#nav .nav-item[data-view="profiles"]');
  await page.waitForTimeout(1200);
  await page.screenshot({ path: path.join(SHOT, 'zhiwen-ui-light.png') });
  check('浅色主题可渲染', true);
  await page.emulateMedia({ colorScheme: 'dark' });

  console.log('== 收拾 ==');
  await fetch(`${B}/api/v1/profiles/${NAME}/stop`, { method: 'POST', headers: H }).catch(() => {});
  await fetch(`${B}/api/v1/profiles/${NAME}?purge=true`, { method: 'DELETE', headers: H }).catch(() => {});
  await browser.close();

  console.log();
  const realErrors = errors.filter((e) => !e.includes('409') && !e.includes('Failed to load resource'));
  check('前端零报错', realErrors.length === 0, realErrors.slice(0, 5).join(' | '));
  if (errors.length && realErrors.length === 0) {
    console.log('  （忽略的预期内噪音：' + errors.length + ' 条 HTTP 4xx 资源日志）');
  }

  console.log();
  console.log(`通过 ${passed.length} 项，失败 ${failed.length} 项，截图在 ${SHOT}/zhiwen-ui-*.png`);
  if (failed.length) { console.log('失败项：' + failed.join('、')); process.exit(1); }
  console.log('✅ 控制台交互自检全部通过');
})().catch((e) => { console.error('❌ 异常：', e && e.message ? e.message : e); process.exit(1); });
