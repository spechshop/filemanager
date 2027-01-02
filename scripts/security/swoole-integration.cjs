'use strict';
require('./large-download.cjs');
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const net = require('node:net');
const {spawn, execFileSync} = require('node:child_process');
const {once} = require('node:events');
const WebSocket = require('ws');
const {JSDOM} = require('jsdom');
const ROOT = path.resolve(__dirname, '../..');
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
async function listen(server) { server.listen(0, '127.0.0.1'); await once(server, 'listening'); return server.address().port; }
async function socket(url, origin = 'http://localhost') {
    const ws = new WebSocket(url, {origin, handshakeTimeout: 1500}); ws.on('error', () => {});
    await new Promise((resolve, reject) => { ws.once('open', resolve); ws.once('error', reject); }); return ws;
}
async function closed(ws) { if (ws.readyState === WebSocket.CLOSED) return; await Promise.race([once(ws, 'close'), delay(2200).then(() => { throw new Error('denied connection stayed active'); })]); }
test('real Swoole HTTP + WebSocket denied operations have no file/upload/process/bridge effects', {timeout: 25000}, async () => {
    const php = process.env.SECURITY_PHP_BINARY || 'php';
    assert.equal(execFileSync(php, ['-r', 'echo extension_loaded("swoole") ? "yes" : "no";']).toString(), 'yes', 'Swoole required; no silent skip');
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'fm-swoole-')); fs.mkdirSync(path.join(tmp, 'files')); fs.mkdirSync(path.join(tmp, 'outside'));
    const sentinel = path.join(tmp, 'files/keep'); fs.writeFileSync(sentinel, 'KEEP'); const outside = path.join(tmp, 'outside/secret'); fs.writeFileSync(outside, 'PRIVATE');
    const tokens = {owner: {expire: Math.floor(Date.now() / 1000) + 3600, allowedRoots: [path.join(tmp, 'files')], terminal: true, admin: true}, other: {expire: Math.floor(Date.now() / 1000) + 3600}, expired: {expire: 1}};
    const tokenFile = path.join(tmp, 'tokens.json'); const save = () => fs.writeFileSync(tokenFile, JSON.stringify(tokens)); save();
    let bridgeConnections = 0;
    const bridge = net.createServer(connection => { bridgeConnections++; connection.destroy(); }); const bridgePort = await listen(bridge);
    const reservation = net.createServer(); const port = await listen(reservation); await new Promise(resolve => reservation.close(resolve));
    const uploadReservation = net.createServer(); const uploadPort = await listen(uploadReservation); await new Promise(resolve => uploadReservation.close(resolve));
    const base = `http://127.0.0.1:${port}`, uploadBase = `http://127.0.0.1:${uploadPort}`;
    const child = spawn(php, [path.join(ROOT, 'scripts/security/fixtures/swoole-server.php')], {cwd: tmp, env: {...process.env, SECURITY_HTTP_PORT: String(port), FILEMANAGER_UPLOAD_PORT: String(uploadPort), FILEMANAGER_DATA_DIR: tmp, FILEMANAGER_ORIGIN: 'http://localhost', FILEMANAGER_ALLOWED_ROOTS: JSON.stringify([path.join(tmp, 'files')]), FILEMANAGER_TOKENS_FILE: tokenFile, FILEMANAGER_PTY_PORT: String(bridgePort)}, stdio: ['ignore', 'pipe', 'pipe']});
    let output = ''; child.stdout.on('data', chunk => { output += chunk; }); child.stderr.on('data', chunk => { output += chunk; });
    const sockets = [];
    try {
        for (let i = 0; i < 100 && !output.includes('SECURITY_FIXTURE_READY') && child.exitCode === null; i++) await delay(30);
        assert.equal(child.exitCode, null, output); assert.ok(output.includes('SECURITY_FIXTURE_READY'), output);
        // Exercise the production browser bootstrap against real HTTP auth,
        // including the 401 that previously left its loading dots forever.
        const browser = new JSDOM(fs.readFileSync(path.join(ROOT, 'plugins/Request/modules/angryPart.html'), 'utf8')
            + '<div id="fp"></div><div id="loadingPage"></div><div id="navContent" style="display:none"></div><div id="messageModalWelcome"></div>',
            {url: base, runScripts: 'outside-only'});
        try {
            const w = browser.window, requests = [];
            w.Request = Request; w.Headers = Headers; w.AbortController = AbortController;
            w.fetch = (url, options) => { requests.push(new URL(url, base).pathname); return fetch(new URL(url, base), options); };
            w.eval(fs.readFileSync(path.join(ROOT, 'js/jquery-3.3.1.min.js'), 'utf8'));
            w.jQuery.fn.modal = () => {};
            let boot;
            const timer = w.setTimeout.bind(w);
            w.setTimeout = (fn, ms, ...args) => ms === 800 ? (boot = fn, 1) : timer(fn, ms, ...args);
            w.refAll = async () => {};
            w.localStorage.setItem('tokenBrowser', 'unregistered-fixture');
            w.eval(fs.readFileSync(path.join(ROOT, 'js/auth-transport.js'), 'utf8'));
            const bootstrap = fs.readFileSync(path.join(ROOT, 'js/jquery.toast.min.js'), 'utf8');
            w.eval(bootstrap.slice(bootstrap.indexOf('function initializeBrowserCredential()'), bootstrap.indexOf('\nfunction copyDivToClipboard')));
            const denied = await Promise.allSettled([
                w.FMAuth.socketUrl(base.replace('http:', 'ws:') + '/unregistered-fixture'),
                w.FMAuth.socketUrl(base.replace('http:', 'ws:') + '/unregistered-fixture-lsp'),
                boot(),
            ]);
            assert.equal(denied[0].reason.status, 401, String(denied[0].reason) + '\n' + output);
            assert.equal(denied[1].reason.status, 401, String(denied[1].reason));
            assert.deepEqual(requests, ['/checkToken'], 'one auth check, no unauthorized ticket requests');
            assert.equal(w.document.getElementById('loadingPage').style.display, 'none');
            assert.equal(w.document.getElementById('angryPart').style.display, 'block');
            assert.match(w.document.getElementById('authErrorTitle').textContent, /não autorizado/);
            assert.equal(w.FMAuth.shouldRetry(denied[0].reason), false);
            w.localStorage.setItem('tokenBrowser', 'owner');
            await boot();
            assert.equal(w.document.getElementById('navContent').style.display, 'block');
            assert.equal(w.document.getElementById('angryPart').style.display, 'none');
            const authorizedSocket = await w.FMAuth.socketUrl(base.replace('http:', 'ws:') + '/owner-browser');
            assert.match(authorizedSocket, /\/ws\/[a-f0-9]{64}$/);
            const connection = await socket(authorizedSocket); sockets.push(connection);
            assert.equal(connection.readyState, WebSocket.OPEN);
            const listing = await w.fetch('/syncPath?tokenBrowser=owner&path=');
            assert.equal(listing.status, 200);
            assert.ok((await listing.json()).information.some(entry => entry.path === sentinel));
            // Run the actual search panel through ticket issuance and message
            // authentication, not just an independently constructed WS payload.
            const searchFile = path.join(tmp, 'files/.env');
            fs.writeFileSync(searchFile, 'KEY=synthetic-fixture\n');
            const searchPage = new JSDOM(fs.readFileSync(path.join(ROOT, 'plugins/Request/pages/index.html'), 'utf8'));
            w.document.body.insertAdjacentHTML('beforeend', searchPage.window.document.getElementById('offcanvasExample').outerHTML);
            searchPage.window.close();
            const directory = w.document.createElement('div');
            directory.id = 'pathInvisible'; directory.textContent = path.join(tmp, 'files'); w.document.body.append(directory);
            w.WebSocket = class extends WebSocket {
                constructor(url) { super(url, {origin: 'http://localhost'}); sockets.push(this); }
            };
            w.getIconFile = () => '';
            w.Swal = {fire: options => { throw new Error(JSON.stringify(options)); }};
            const searchSource = fs.readFileSync(path.join(ROOT, 'plugins/Request/modules/includes/offCanvas.html'), 'utf8');
            w.eval(searchSource.match(/<script>([\s\S]*?)<\/script>/)[1]);
            w.document.getElementById('contentOffCanvasSearch').value = 'KEY=';
            w.searchInternal();
            const status = w.document.getElementById('searchStatus');
            for (let i = 0; i < 150 && !status.textContent.includes('Busca concluída.'); i++) await delay(20);
            assert.match(status.textContent, /Busca concluída.*encontrados: 1.*analisados: 2/, output);
            assert.ok(w.document.getElementById('listFoundSearch').textContent.includes(searchFile));
            assert.equal(w.document.getElementById('searchPauseBtn').disabled, true);
            assert.equal(w.document.getElementById('searchCancelBtn').disabled, true);
            // A broken or out-of-scope link elsewhere in the tree must not
            // disconnect a read-only search before it can return any results.
            const nested = path.join(tmp, 'files/nested');
            fs.mkdirSync(nested);
            fs.writeFileSync(path.join(nested, '.env'), 'TOKEN=nested-fixture\n');
            fs.writeFileSync(searchFile, 'TOKEN=root-fixture\n');
            fs.writeFileSync(path.join(tmp, 'outside/.env'), 'TOKEN=outside-fixture\n');
            const links = [path.join(tmp, 'files/broken'), path.join(tmp, 'files/escape'), path.join(nested, 'loop')];
            fs.symlinkSync('missing-target', links[0]);
            fs.symlinkSync(path.join(tmp, 'outside'), links[1]);
            fs.symlinkSync(path.join(tmp, 'files'), links[2]);
            w.document.getElementById('contentOffCanvasSearch').value = 'TOKEN=';
            w.searchInternal();
            for (let i = 0; i < 150 && !status.textContent.includes('Busca concluída.'); i++) await delay(20);
            assert.match(status.textContent, /Busca concluída.*encontrados: 2/, output);
            const found = w.document.getElementById('listFoundSearch').textContent;
            assert.ok(found.includes(searchFile));
            assert.ok(found.includes(path.join(nested, '.env')));
            assert.ok(!found.includes('outside') && !found.includes('escape'));
            assert.equal(sockets.at(-1).readyState, WebSocket.OPEN);
            const httpSearch = await w.fetch('/searchInFile?tokenBrowser=owner', {
                method: 'POST', headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                body: new URLSearchParams({search: 'TOKEN=', path: path.join(tmp, 'files')}),
            });
            assert.equal(httpSearch.status, 200);
            const httpResults = await httpSearch.json();
            assert.equal(httpResults.success, true);
            assert.equal(httpResults.information.length, 2);
            assert.ok(httpResults.information.every(file => !file.includes('outside') && !file.includes('escape')));
            for (const invalidDirectory of [path.join(tmp, 'outside'), path.join(tmp, 'files/missing')]) {
                directory.textContent = invalidDirectory;
                w.beginSearch('TOKEN=');
                for (let i = 0; i < 150 && !/não está disponível|Não foi possível concluir/.test(status.textContent); i++) await delay(20);
                assert.match(status.textContent, /não está disponível|Não foi possível concluir/, output);
                assert.equal(sockets.at(-1).readyState, WebSocket.OPEN);
                assert.equal(w.document.getElementById('searchCancelBtn').disabled, true);
            }
            // Starting from a selected file searches its containing directory.
            directory.textContent = searchFile;
            w.beginSearch('TOKEN=');
            for (let i = 0; i < 150 && !status.textContent.includes('Busca concluída.'); i++) await delay(20);
            assert.match(status.textContent, /Busca concluída.*encontrados: 2/, output);
            for (const link of links) fs.unlinkSync(link);
            fs.rmSync(nested, {recursive: true});
            fs.unlinkSync(searchFile);
        } finally { browser.window.close(); }
        for (const token of ['', 'invalid', 'expired', 'revoked']) {
            const response = await fetch(`${base}/deleteFile?tokenBrowser=${token}&path=${encodeURIComponent(sentinel)}`);
            assert.equal(response.status, 401); assert.equal(fs.readFileSync(sentinel, 'utf8'), 'KEEP');
        }
        for (const endpoint of ['deleteFile', 'downloadFile']) {
            const response = await fetch(`${base}/${endpoint}?tokenBrowser=owner&path=${encodeURIComponent(outside)}`);
            assert.equal(response.status, 403); assert.ok(!(await response.text()).includes('PRIVATE')); assert.equal(fs.readFileSync(outside, 'utf8'), 'PRIVATE');
        }
        const form = new FormData(); form.append('files[]', new Blob(['UPLOAD']), 'upload.txt');
        const upload = await fetch(`${uploadBase}/uploadFile?tokenBrowser=owner&path=${encodeURIComponent(path.join(tmp, 'outside'))}`, {method: 'POST', body: form});
        assert.equal(upload.status, 403); assert.equal(fs.existsSync(path.join(tmp, 'outside/upload.txt')), false);
        const validForm = new FormData(); validForm.append('files[]', new Blob(['VALID-UPLOAD']), 'valid.txt');
        const validUpload = await fetch(`${uploadBase}/uploadFile?tokenBrowser=owner&path=${encodeURIComponent(path.join(tmp, 'files'))}`, {method: 'POST', body: validForm});
        assert.equal(validUpload.status, 200); assert.equal((await validUpload.json()).success, true); assert.equal(fs.readFileSync(path.join(tmp, 'files/valid.txt'), 'utf8'), 'VALID-UPLOAD');
        const batchForm = new FormData();
        for (let i = 0; i < 40; i++) batchForm.append('files[]', new Blob([`batch-${i}`]), `batch & ${i}.txt`);
        batchForm.append('files[]', new Blob([]), 'empty.txt');
        const batchUpload = await fetch(`${uploadBase}/uploadFile?path=${encodeURIComponent(path.join(tmp, 'files'))}`, {method: 'POST', headers: {Authorization: 'Bearer owner'}, body: batchForm});
        assert.equal(batchUpload.status, 200); assert.equal((await batchUpload.json()).success, true);
        for (let i = 0; i < 40; i++) assert.equal(fs.readFileSync(path.join(tmp, `files/batch & ${i}.txt`), 'utf8'), `batch-${i}`);
        assert.equal(fs.statSync(path.join(tmp, 'files/empty.txt')).size, 0);
        // Browser folder manifests keep paths separate from multipart basenames.
        const folderForm = new FormData();
        const folderPaths = ['loose.txt', 'project/same.txt', 'project/nested/same.txt'];
        folderPaths.forEach((name, i) => folderForm.append('files[]', new Blob([`folder-${i}`]), path.basename(name)));
        folderForm.append('uploadPaths', JSON.stringify(folderPaths));
        folderForm.append('uploadDirectories', JSON.stringify(['project', 'project/nested', 'project/empty']));
        const folderResponse = await fetch(`${uploadBase}/uploadFile?path=${encodeURIComponent(path.join(tmp, 'files'))}`, {method: 'POST', headers: {Authorization: 'Bearer owner'}, body: folderForm});
        assert.equal(folderResponse.status, 200); assert.equal((await folderResponse.json()).success, true);
        folderPaths.forEach((name, i) => assert.equal(fs.readFileSync(path.join(tmp, 'files', name), 'utf8'), `folder-${i}`));
        assert.equal(fs.statSync(path.join(tmp, 'files/project/empty')).isDirectory(), true);
        const emptyFolder = new FormData();
        emptyFolder.append('uploadPaths', '[]'); emptyFolder.append('uploadDirectories', '["empty-only/subfolder"]');
        const emptyResponse = await fetch(`${uploadBase}/uploadFile?path=${encodeURIComponent(path.join(tmp, 'files'))}`, {method: 'POST', headers: {Authorization: 'Bearer owner'}, body: emptyFolder});
        assert.equal(emptyResponse.status, 200); assert.equal((await emptyResponse.json()).success, true);
        assert.equal(fs.statSync(path.join(tmp, 'files/empty-only/subfolder')).isDirectory(), true);
        for (const badPath of ['../outside/escape.txt', '/absolute.txt', 'project/../escape.txt', 'project//escape.txt', 'project/\\escape.txt']) {
            const form = new FormData(); form.append('files[]', new Blob(['bad']), 'escape.txt');
            form.append('uploadPaths', JSON.stringify([badPath]));
            form.append('uploadDirectories', '["must-not-create"]');
            const denied = await fetch(`${uploadBase}/uploadFile?path=${encodeURIComponent(path.join(tmp, 'files'))}`, {method: 'POST', headers: {Authorization: 'Bearer owner'}, body: form});
            assert.equal(denied.status, 403, badPath);
            assert.equal(fs.existsSync(path.join(tmp, 'files/must-not-create')), false);
        }
        const missingFile = new FormData();
        missingFile.append('files[]', new Blob(['x']), 'one.txt');
        missingFile.append('uploadPaths', '["one.txt","missing.txt"]');
        const mismatch = await fetch(`${uploadBase}/uploadFile?path=${encodeURIComponent(path.join(tmp, 'files'))}`, {method: 'POST', headers: {Authorization: 'Bearer owner'}, body: missingFile});
        assert.equal(mismatch.status, 403); assert.equal(fs.existsSync(path.join(tmp, 'files/one.txt')), false);
        const largeForm = new FormData(); largeForm.append('files[]', new Blob([Buffer.alloc(16 * 1024 * 1024, 65)]), 'large.bin');
        const largeUpload = await fetch(`${uploadBase}/uploadFile?path=${encodeURIComponent(path.join(tmp, 'files'))}`, {method: 'POST', headers: {Authorization: 'Bearer owner'}, body: largeForm});
        assert.equal(largeUpload.status, 200); assert.equal((await largeUpload.json()).success, true);
        assert.equal(fs.statSync(path.join(tmp, 'files/large.bin')).size, 16 * 1024 * 1024);
        const listing = await fetch(`${base}/syncPath?tokenBrowser=owner&path=`);
        assert.equal(listing.status, 200);
        const listed = await listing.json();
        assert.equal(listed.currentPath, path.join(tmp, 'files'));
        assert.ok(listed.information.some(file => file.path === sentinel));
        const tree = await fetch(`${base}/treeDetails?tokenBrowser=owner&dir=/`);
        assert.equal(tree.status, 200);
        assert.equal(tree.headers.get('X-FileManager-Root'), path.join(tmp, 'files'));
        // A single non-UTF-8 filename must not turn every listing into HTTP 403.
        const oddFile = Buffer.concat([Buffer.from(path.join(tmp, 'files/')), Buffer.from('odd'), Buffer.from([0xff]), Buffer.from('.txt')]);
        fs.writeFileSync(oddFile, 'ODD');
        fs.writeFileSync(path.join(tmp, 'files/.htaccess'), 'Require all denied\n');
        fs.writeFileSync(path.join(tmp, 'files/cert.pfx'), 'PFX');
        try {
            const treeWithOdd = await fetch(`${base}/treeDetails?tokenBrowser=owner&dir=/`);
            assert.equal(treeWithOdd.status, 200, output);
            const treeNames = Object.values(await treeWithOdd.json());
            assert.ok(treeNames.includes('keep'));
            assert.ok(treeNames.includes('.htaccess'), '.htaccess must be listed');
            assert.ok(treeNames.includes('cert.pfx'), '.pfx must be listed');
            assert.ok(treeNames.includes('odd\\xff.txt'), 'non-UTF-8 name must stay visible in tree listing');
            const listingWithOdd = await fetch(`${base}/syncPath?tokenBrowser=owner&path=`);
            assert.equal(listingWithOdd.status, 200, output);
            const listedOdd = await listingWithOdd.json();
            assert.ok(listedOdd.information.some(file => file.path === sentinel));
            assert.ok(listedOdd.information.some(file => file.name === '.htaccess'));
            assert.ok(listedOdd.information.some(file => file.name === 'cert.pfx'));
            assert.ok(listedOdd.information.some(file => file.name === 'odd\\xff.txt'), 'non-UTF-8 name must stay visible in folder listing');
        } finally { fs.unlinkSync(oddFile); }
        const issued = await fetch(base + '/accessTicket', {method: 'POST', headers: {Authorization: 'Bearer owner'}, body: JSON.stringify({kind: 'websocket', socket: 'owner-ticket-session'})});
        assert.equal(issued.status, 200);
        const ticket = (await issued.json()).ticket;
        assert.match(ticket, /^[a-f0-9]{64}$/);
        const ticketSocket = await socket(`ws://127.0.0.1:${port}/ws/${ticket}`); sockets.push(ticketSocket);
        ticketSocket.send(JSON.stringify({token: 'owner-ticket-session'}));
        const replay = await socket(`ws://127.0.0.1:${port}/ws/${ticket}`); sockets.push(replay); await closed(replay);
        const mediaTicket = await fetch(base + '/accessTicket', {method: 'POST', headers: {Authorization: 'Bearer owner'}, body: JSON.stringify({operation: 'downloadFile', path: sentinel})});
        const scopedTicket = (await mediaTicket.json()).ticket;
        const media = await fetch(`${base}/downloadFile?accessTicket=${scopedTicket}&path=${encodeURIComponent(sentinel)}`);
        assert.equal(await media.text(), 'KEEP');
        const wrongPath = await fetch(`${base}/downloadFile?accessTicket=${scopedTicket}&path=${encodeURIComponent(outside)}`);
        assert.equal(wrongPath.status, 401);
        const wrongOperation = await fetch(`${base}/deleteFile?accessTicket=${scopedTicket}&path=${encodeURIComponent(sentinel)}`);
        assert.equal(wrongOperation.status, 403); assert.equal(fs.readFileSync(sentinel, 'utf8'), 'KEEP');
        const forbidden = await fetch(`${base}/deleteFile?tokenBrowser=owner&path=${encodeURIComponent(sentinel)}`, {headers: {Origin: 'https://evil.invalid'}});
        assert.equal(forbidden.status, 403); assert.equal(fs.readFileSync(sentinel, 'utf8'), 'KEEP');
        for (const url of ['/plugins/configInterface.json', '/package-lock.json', '/sessions-terminals.json', '/database/tokens.lotus']) {
            const response = await fetch(base + url); assert.equal(response.status, 404); assert.ok(!(await response.text()).includes('owner'));
        }
        const wrong = await socket(`ws://127.0.0.1:${port}/owner-terminal`, 'https://evil.invalid'); sockets.push(wrong); await closed(wrong);
        const missing = await socket(`ws://127.0.0.1:${port}/`); sockets.push(missing); await closed(missing);
        const stolen = await socket(`ws://127.0.0.1:${port}/owner-terminal`); sockets.push(stolen);
        stolen.send(JSON.stringify({token: 'other-terminal', isCodex: true, command: 'touch UNAUTHORIZED\n'})); await closed(stolen);
        assert.equal(bridgeConnections, 0, 'identity substitution must never connect to PTY');
        const active = await socket(`ws://127.0.0.1:${port}/owner-terminal`); sockets.push(active);
        tokens.owner.revoked = true; save(); await closed(active);
        const reconnect = await socket(`ws://127.0.0.1:${port}/owner-terminal`); sockets.push(reconnect); await closed(reconnect);
        assert.equal(bridgeConnections, 0); assert.equal(fs.existsSync(path.join(tmp, 'files/UNAUTHORIZED')), false);
        const response = await fetch(`${base}/deleteFile?tokenBrowser=owner&path=${encodeURIComponent(sentinel)}`);
        assert.equal(response.status, 401); assert.equal(fs.readFileSync(sentinel, 'utf8'), 'KEEP');
        assert.ok(!output.includes('tokenBrowser=') && !output.includes('touch UNAUTHORIZED'), 'logs exclude credentials and commands');
    } finally {
        for (const ws of sockets) if (ws.readyState !== WebSocket.CLOSED) ws.terminate();
        child.kill('SIGTERM'); await Promise.race([once(child, 'exit').catch(() => {}), delay(1500)]); if (child.exitCode === null) child.kill('SIGKILL');
        await new Promise(resolve => bridge.close(resolve)); fs.rmSync(tmp, {recursive: true, force: true});
    }
});

