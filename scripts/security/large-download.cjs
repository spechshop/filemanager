'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const net = require('node:net');
const http = require('node:http');
const http2 = require('node:http2');
const crypto = require('node:crypto');
const {spawn, execFileSync} = require('node:child_process');
const {once} = require('node:events');
const ROOT = path.resolve(__dirname, '../..');
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

async function fixture(tls, fn, options = {}) {
    const php = process.env.SECURITY_PHP_BINARY || 'php';
    assert.equal(execFileSync(php, ['-r', 'echo extension_loaded("swoole") ? "yes" : "no";']).toString(), 'yes');
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'fm-large-download-'));
    const root = path.join(tmp, 'files'); fs.mkdirSync(root);
    const file = path.join(root, 'backup.gz');
    const sparse = path.join(root, 'sparse.gz');
    const block = crypto.randomBytes(1024 * 1024);
    const expected = crypto.createHash('sha256');
    const fd = fs.openSync(file, 'w');
    for (let i = 0; i < 64; i++) { fs.writeSync(fd, block); expected.update(block); }
    fs.closeSync(fd);
    const size = fs.statSync(file).size;
    const sparseFd = fs.openSync(sparse, 'w');
    fs.writeSync(sparseFd, Buffer.from('end-of-large-file'), 0, 17, 3 * 1024 ** 3);
    fs.closeSync(sparseFd);
    const tokenFile = path.join(tmp, 'tokens.json');
    const tokens = {fixture: {expire: Math.floor(Date.now() / 1000) + 3600, allowedRoots: [root]}};
    const save = () => {
        fs.writeFileSync(tokenFile + '.tmp', JSON.stringify(tokens));
        fs.renameSync(tokenFile + '.tmp', tokenFile);
    };
    save();
    const reservation = net.createServer();
    reservation.listen(0, '127.0.0.1'); await once(reservation, 'listening');
    const port = reservation.address().port; await new Promise(resolve => reservation.close(resolve));
    const env = {...process.env, SECURITY_HTTP_PORT: String(port), SECURITY_DOWNLOAD_TEST: '1',
        FILEMANAGER_DATA_DIR: tmp, FILEMANAGER_TOKENS_FILE: tokenFile,
        FILEMANAGER_ALLOWED_ROOTS: JSON.stringify([root]), FILEMANAGER_FILESYSTEM_PER_USER: '1'};
    if (options.noSnapshots) {
        env.FILEMANAGER_TEMP_DIR = path.join(tmp, 'not-a-directory');
        fs.writeFileSync(env.FILEMANAGER_TEMP_DIR, 'fixture');
        env.FILEMANAGER_ARCHIVE_BYTES = String(4 * 1024 ** 3);
    }
    if (tls) {
        env.TUNNEL_FIXTURE_CERT = path.join(tmp, 'cert.pem');
        env.TUNNEL_FIXTURE_KEY = path.join(tmp, 'key.pem');
        execFileSync('openssl', ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
            '-subj', '/CN=localhost', '-addext', 'subjectAltName=DNS:localhost',
            '-keyout', env.TUNNEL_FIXTURE_KEY, '-out', env.TUNNEL_FIXTURE_CERT], {stdio: 'ignore'});
    }
    const child = spawn(php, [path.join(ROOT, 'scripts/security/fixtures/swoole-server.php')], {cwd: tmp, env});
    let logs = ''; child.stdout.on('data', b => logs += b); child.stderr.on('data', b => logs += b);
    const base = (tls ? 'https' : 'http') + '://127.0.0.1:' + port;
    try {
        for (let i = 0; i < 150 && !logs.includes('SECURITY_FIXTURE_READY') && child.exitCode === null; i++) await wait(30);
        assert.ok(logs.includes('SECURITY_FIXTURE_READY'), logs);
        await fn({base, pathFor: f => '/downloadFile?path=' + encodeURIComponent(f), file, sparse, size,
            expected: expected.digest('hex'), save, tokens, cert: tls ? fs.readFileSync(env.TUNNEL_FIXTURE_CERT) : null});
        assert.equal(child.exitCode, null, logs);
        assert.doesNotMatch(logs, /SECURITY_DOWNLOAD_WORKER_ERROR|signal (?:6|abort)|SIGABRT|core dumped/i);
    } finally {
        child.kill('SIGTERM'); await Promise.race([once(child, 'exit').catch(() => {}), wait(1500)]);
        if (child.exitCode === null && child.signalCode === null) child.kill('SIGKILL');
        fs.rmSync(tmp, {recursive: true, force: true});
    }
}

function http1(base, url, headers = {}, method = 'GET') {
    return new Promise((resolve, reject) => {
        const request = http.request(base + url, {headers: {Authorization: 'Bearer fixture', ...headers}, method}, resolve);
        request.on('error', reject); request.end();
    });
}
async function digest(stream, slow = false) {
    const hash = crypto.createHash('sha256'); let size = 0;
    for await (const chunk of stream) { hash.update(chunk); size += chunk.length; if (slow) await wait(1); }
    return {size, hash: hash.digest('hex')};
}
async function body(stream) { const chunks = []; for await (const chunk of stream) chunks.push(chunk); return Buffer.concat(chunks).toString(); }

test('real HTTP/1.1 download: hash, HEAD, range beyond 2 GiB, disconnect and resume', {timeout: 90000}, async () => {
    await fixture(false, async ({base, pathFor, file, sparse, size, expected, tokens, save}) => {
        const url = pathFor(file);
        const head = await http1(base, url, {}, 'HEAD');
        assert.equal(head.statusCode, 200); assert.equal(Number(head.headers['content-length']), size);
        assert.equal((await body(head)), '');
        const tag = head.headers.etag; assert.ok(tag);
        const start = performance.now();
        const full = await http1(base, url);
        assert.equal(full.statusCode, 200);
        assert.deepEqual(await digest(full, true), {size, hash: expected});
        console.log('64 MiB HTTP/1.1, slow-consumer fixture:', ((performance.now() - start) / 1000).toFixed(2), 's');
        const tail = await http1(base, pathFor(sparse), {Range: 'bytes=3221225472-'});
        assert.equal(tail.statusCode, 206);
        assert.equal(tail.headers['content-range'], 'bytes 3221225472-3221225488/3221225489');
        assert.equal(await body(tail), 'end-of-large-file');
        const invalid = await http1(base, url, {Range: 'bytes=999999999999-'});
        assert.equal(invalid.statusCode, 416); assert.equal(await body(invalid), '');
        const partial = await http1(base, url);
        partial.on('error', () => {});
        await once(partial, 'data');
        partial.destroy();
        await wait(350);
        const resumed = await http1(base, url, {Range: 'bytes=-32', 'If-Range': tag});
        assert.equal(resumed.statusCode, 206);
        assert.equal((await digest(resumed)).size, 32);
        const active = await http1(base, url);
        active.pause();
        tokens.fixture.revoked = true; save();
        // The finite socket/pipe buffers may already contain authorized bytes.
        // They cannot contain the full 64 MiB; the connection must fail.
        await assert.rejects(digest(active));
        delete tokens.fixture.revoked; save();
        await wait(350);
        const after = await http1(base, url, {Range: 'bytes=0-15'});
        assert.equal(after.statusCode, 206); assert.equal((await digest(after)).size, 16);
    });
});

test('real TLS HTTP/2 download: flow control, exact bytes and full 3 GiB transfer', {timeout: 240000}, async () => {
    await fixture(true, async ({base, pathFor, file, sparse, size, expected, cert}) => {
        const session = http2.connect(base, {ca: cert, servername: 'localhost'});
        try {
            const request = session.request({':path': pathFor(file), authorization: 'Bearer fixture'});
            request.end();
            const [headers] = await once(request, 'response');
            assert.equal(headers[':status'], 200);
            assert.deepEqual(await digest(request, true), {size, hash: expected});
            // Sparse fixture avoids writing 3 GiB to disk, but the entire
            // logical file must traverse the broker, TLS and HTTP/2.
            const zero = Buffer.alloc(1024 * 1024);
            const hash = crypto.createHash('sha256');
            for (let i = 0; i < 3072; i++) hash.update(zero);
            hash.update('end-of-large-file');
            const large = session.request({':path': pathFor(sparse), authorization: 'Bearer fixture'});
            const start = performance.now();
            large.end();
            const [largeHeaders] = await once(large, 'response');
            assert.equal(largeHeaders[':status'], 200);
            assert.deepEqual(await digest(large), {size: 3 * 1024 ** 3 + 17, hash: hash.digest('hex')});
            console.log('3 GiB TLS HTTP/2 fixture:', ((performance.now() - start) / 1000).toFixed(2), 's');
            const canceled = session.request({':path': pathFor(file), authorization: 'Bearer fixture'});
            canceled.end();
            await once(canceled, 'data');
            const closed = once(canceled, 'close');
            canceled.close(http2.constants.NGHTTP2_CANCEL);
            await closed;
        } finally { session.destroy(); }
        await wait(350);
        const resumedSession = http2.connect(base, {ca: cert, servername: 'localhost'});
        try {
            const resumed = resumedSession.request({':path': pathFor(file), authorization: 'Bearer fixture', range: 'bytes=-32'});
            resumed.end();
            const [headers] = await once(resumed, 'response');
            assert.equal(headers[':status'], 206);
            assert.equal((await digest(resumed)).size, 32);
        } finally { resumedSession.destroy(); }
    });
});

test('real Swoole ZIP and UNZIP stream a complete 3 GiB archive without snapshots', {timeout: 240000}, async () => {
    await fixture(false, async ({base, sparse}) => {
        const root = path.dirname(sparse);
        const auth = {Authorization: 'Bearer fixture'};
        const form = new URLSearchParams();
        form.append('files[]', sparse);
        const started = performance.now();
        const compressed = await fetch(base + '/compressMultipleFiles?path=' + encodeURIComponent(root), {
            method: 'POST', headers: auth, body: form, signal: AbortSignal.timeout(180000)
        });
        assert.equal(compressed.status, 200, await compressed.clone().text());
        const result = await compressed.json();
        assert.equal(result.success, true, JSON.stringify(result));
        const archive = result.path;
        assert.ok(fs.statSync(archive).size > 3 * 1024 ** 3);
        console.log('3 GiB ZIP (stored, no snapshot):', ((performance.now() - started) / 1000).toFixed(2), 's');
        const extractStarted = performance.now();
        const decompressed = await fetch(base + '/decompressFile', {
            method: 'POST', headers: {...auth, 'Content-Type': 'application/json'},
            body: JSON.stringify({path: root, namefile: path.basename(archive), type: 'yes'}),
            signal: AbortSignal.timeout(180000)
        });
        assert.equal(decompressed.status, 200, await decompressed.clone().text());
        assert.equal((await decompressed.json()).success, true);
        console.log('3 GiB UNZIP (no snapshot):', ((performance.now() - extractStarted) / 1000).toFixed(2), 's');
        const output = path.join(root, path.parse(archive).name, path.basename(sparse));
        const expected = await digest(fs.createReadStream(sparse));
        assert.deepEqual(await digest(fs.createReadStream(output)), expected);
        assert.equal(expected.size, 3 * 1024 ** 3 + 17);
        assert.equal(fs.readdirSync(root).some(name => name.startsWith('.fm-archive-')), false);
    }, {noSnapshots: true});
});
