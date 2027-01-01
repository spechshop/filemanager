"use strict";
const bridgeAuth = require('./scripts/security/bridge-auth.cjs');

const { AsyncLocalStorage } = require('node:async_hooks');
const actionContext = new AsyncLocalStorage();
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { WebSocketServer, WebSocket } = require("ws");

const ROOT = fs.realpathSync(__dirname);
const ENV_FILE = path.join(ROOT, ".env");
if (fs.existsSync(ENV_FILE)) {
    if (typeof process.loadEnvFile !== "function") {
        throw new Error("O Codex Agent requer Node.js 20.12 ou mais recente para carregar o arquivo .env.");
    }
    process.loadEnvFile(ENV_FILE);
}

const HOST = "127.0.0.1";
const PORT = Number.parseInt(process.env.CODEX_AGENT_PORT || "3091", 10);
const FILES_ROOT = fs.realpathSync(process.env.FILEMANAGER_INITIAL_DIRECTORY || path.join(ROOT, "files"));
const MAX_MESSAGE_BYTES = bridgeAuth.limit('WS_MESSAGE_BYTES', 131072);
const MAX_PROMPT_CHARS = 64 * 1024;
const REQUEST_TIMEOUT_MS = 30_000;
const LOGIN_TIMEOUT_MS = 30_000;
const TURN_LIMIT_PER_MINUTE = 10;
const ACCESS_TOKEN_HOME = path.join(os.homedir(), ".codex", "filemanager-access-token");
const PERMISSION_MODES = Object.freeze({
    "read-only": Object.freeze({ approvalPolicy: "on-request", sandbox: "read-only" }),
    agent: Object.freeze({ approvalPolicy: "on-request", sandbox: "workspace-write" }),
    "agent-full": Object.freeze({ approvalPolicy: "never", sandbox: "danger-full-access" }),
});

let codexProcess = null;
let codexReady = false;
let codexStarting = false;
let codexAuthMode = "none";
let preparedCodexEnvironment = null;
let accessTokenRejected = false;
let stopping = false;
let restartAttempt = 0;
let nextRpcId = 1;
let restartTimer = null;
const commandProcesses = new Set();

const clients = new Set();
const pendingRpc = new Map();
const pendingServerRequests = new Map();
const ThreadScope = require('./scripts/security/thread-scope.cjs');
const threadScope = new ThreadScope(path.join(process.env.FILEMANAGER_DATA_DIR || path.join(ROOT, '.runtime'), 'codex-thread-owners.json'));
const threadOwners = new Map();
const threadWorkspaces = new Map();
const activeTurns = new Map();
const turnContexts = new Map();
const threadSessions = new Map();
const threadTokenUsage = new Map();

function redact(value) {
    return String(value)
        .replace(/(CODEX_ACCESS_TOKEN\s*[=:]\s*)\S+/gi, "$1[redacted]")
        .replace(/\b(sk-[A-Za-z0-9_-]{12,})\b/g, "[redacted]");
}

function log(message) {
    process.stderr.write(`[codex-agent] ${redact(message)}\n`);
}

function runCodexCommand(executable, args, env, input = "") {
    return new Promise((resolve) => {
        let stdout = "";
        let stderr = "";
        let settled = false;
        let timer;
        const child = spawn(executable, args, {
            cwd: ROOT,
            env,
            stdio: ["pipe", "pipe", "pipe"],
        });
        commandProcesses.add(child);
        child.once("close", () => commandProcesses.delete(child));
        const finish = (result) => {
            if (settled) return;
            settled = true;
            clearTimeout(timer);
            resolve({ ...result, stdout, stderr });
        };
        timer = setTimeout(() => {
            child.kill("SIGTERM");
            finish({ code: null, signal: "SIGTERM", timedOut: true });
        }, LOGIN_TIMEOUT_MS);
        child.stdout.on("data", (chunk) => { stdout = (stdout + chunk).slice(-4000); });
        child.stderr.on("data", (chunk) => { stderr = (stderr + chunk).slice(-4000); });
        child.on("error", (error) => finish({ code: null, signal: null, error, timedOut: false }));
        child.on("exit", (code, signal) => finish({ code, signal, timedOut: false }));
        child.stdin.on("error", () => {});
        child.stdin.end(input);
    });
}

function baseCodexEnvironment(managedPaths) {
    const env = { ...process.env, PATH: managedPaths };
    // Current Codex releases import enterprise tokens through `codex login
    // --with-access-token`. Leaving the raw variable in app-server's environment
    // can override a healthy cached ChatGPT session with a revoked token.
    delete env.CODEX_ACCESS_TOKEN;
    delete env.FILEMANAGER_BRIDGE_SECRET;
    return env;
}

async function prepareCodexEnvironment(executable, managedPaths) {
    if (preparedCodexEnvironment) return preparedCodexEnvironment;

    const localEnv = baseCodexEnvironment(managedPaths);
    const accessToken = process.env.CODEX_ACCESS_TOKEN?.trim();
    const status = await runCodexCommand(executable, ["login", "status"], localEnv);
    if (status.code === 0) {
        codexAuthMode = "chatgpt";
        preparedCodexEnvironment = localEnv;
        log("Autenticação preparada com a sessão ChatGPT local.");
        return preparedCodexEnvironment;
    }

    if (accessToken && !accessTokenRejected) {
        try {
            fs.mkdirSync(ACCESS_TOKEN_HOME, { recursive: true, mode: 0o700 });
            const accessTokenEnv = { ...localEnv, CODEX_HOME: ACCESS_TOKEN_HOME };
            const login = await runCodexCommand(
                executable,
                ["login", "--with-access-token"],
                accessTokenEnv,
                `${accessToken}\n`,
            );
            if (login.code === 0) {
                codexAuthMode = "access-token";
                preparedCodexEnvironment = accessTokenEnv;
                log("Autenticação preparada com o token de acesso do workspace.");
                return preparedCodexEnvironment;
            }
            log(`Token de acesso recusado durante o login (code=${login.code ?? "null"}).`);
        } catch (error) {
            log(`Não foi possível preparar o token de acesso (${error.message}).`);
        }
        accessTokenRejected = true;
    }

    codexAuthMode = "none";
    if (accessToken) {
        throw new Error("CODEX_ACCESS_TOKEN foi recusado. Execute `codex login` ou gere um novo token do workspace.");
    }
    throw new Error("Codex não está autenticado. Execute `codex login` como o usuário do serviço ou configure CODEX_ACCESS_TOKEN.");
}

function findCodexBinary() {
    const pathCandidates = (process.env.PATH || "")
        .split(path.delimiter)
        .filter(Boolean)
        .map((directory) => path.join(directory, "codex"));
    const candidates = [
        process.env.CODEX_BIN,
        path.join(ROOT, ".runtime", "codex", "bin", "codex"),
        path.join(ROOT, ".runtime", "node", "bin", "codex"),
        ...pathCandidates,
        path.join(os.homedir(), ".local", "bin", "codex"),
        "/usr/local/bin/codex",
        "/usr/bin/codex",
        "/home/lotus/.local/bin/codex"
    ].filter(Boolean);
    for (const candidate of candidates) {
        try {
            fs.accessSync(candidate, fs.constants.X_OK);
            return candidate;
        } catch {
            // Try the next known installation location.
        }
    }
    throw new Error("Codex CLI não foi encontrado no runtime do File Manager, no PATH nem em ~/.local/bin.");
}

function isInside(base, candidate) {
    const relative = path.relative(base, candidate);
    return relative === "" || (!relative.startsWith("..") && !path.isAbsolute(relative));
}

function resolveWorkspace(value) {
    const requested = typeof value === "string" ? value.trim() : "";
    if (requested.includes("\0")) throw new Error("Diretório de trabalho inválido.");

    const normalized = requested.replaceAll("\\", "/");
    const relative = normalized.replace(/^\/+/, "");
    const relatives = [relative];
    if (relative === "files") {
        relatives.push("");
    } else if (relative.startsWith("files/")) {
        relatives.push(relative.slice("files/".length));
    }

    const candidates = path.isAbsolute(normalized) ? [path.resolve(normalized)] : relatives.map((item) => path.resolve(FILES_ROOT, item || "."));
    if (!path.isAbsolute(normalized) && relative && relative !== "files" && !relative.startsWith("files/")) {
        candidates.push(path.resolve(ROOT, relative));
    }
    if (path.isAbsolute(normalized)) candidates.push(path.resolve(normalized));

    for (const candidate of new Set(candidates)) {
        let real;
        try {
            real = fs.realpathSync(candidate);
        } catch {
            continue;
        }
        // The explorer path chooses the cwd for the next turn. It may point to
        // another project on the same machine; the selected permission mode
        // still defines the sandbox applied to that directory.
        if (!fs.statSync(real).isDirectory()) continue;
        return real;
    }

    throw new Error("A pasta selecionada não existe ou não é um diretório acessível.");
}

function resolveEditorFile(workspace, value) {
    const requested = typeof value === "string" ? value.trim() : "";
    if (!requested || requested.length > 4096 || requested.includes("\0")) {
        throw new Error("Referência de arquivo inválida.");
    }

    const normalized = requested.replaceAll("\\", "/");
    const relative = normalized.replace(/^\/+/, "");
    const candidates = [];
    if (path.isAbsolute(normalized)) candidates.push(path.resolve(normalized));
    // publicPayload removes FILES_ROOT before paths reach the browser (for
    // example, files/onago/document.md becomes /onago/document.md). Restore
    // that public path here before trying paths relative to the workspace.
    candidates.push(path.resolve(FILES_ROOT, relative));
    candidates.push(path.resolve(workspace, relative));
    candidates.push(path.resolve(ROOT, relative));

    for (const candidate of new Set(candidates)) {
        let real;
        try {
            real = fs.realpathSync(candidate);
        } catch {
            continue;
        }
        // A pasta da conversa define o cwd do agente, mas não limita os links
        // que o usuário pode abrir no editor. Para referências, basta o caminho
        // existir e apontar para um arquivo real.
        if (!fs.statSync(real).isFile()) continue;
        return real.replaceAll(path.sep, "/");
    }

    throw new Error("O arquivo referenciado não existe ou não é um arquivo válido.");
}

function publicPath(value) {
    if (typeof value !== "string") return value;
    return value.split(FILES_ROOT).join("") || "/";
}

function publicPayload(value) {
    if (typeof value === "string") return publicPath(value);
    if (Array.isArray(value)) return value.map(publicPayload);
    if (!value || typeof value !== "object") return value;
    return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, publicPayload(item)]));
}

function sendClient(client, payload) {
    if (client.readyState !== WebSocket.OPEN || !bridgeAuth.valid(client.authSession, 'admin')) return;
    bridgeAuth.send(client, JSON.stringify(publicPayload(payload)));
}

function broadcastStatus(status, message) {
    for (const client of clients) {
        sendClient(client, { type: "status", status, message });
    }
}

function sendCodex(message) {
    if (!codexProcess || !codexProcess.stdin.writable) {
        throw new Error("Codex app-server não está disponível.");
    }
    if (codexProcess.stdin.writableLength > bridgeAuth.limit('CODEX_BUFFER_BYTES', 4194304)) throw new Error('Codex input backpressure');
    codexProcess.stdin.write(`${JSON.stringify(message)}\n`);
}

function rpc(method, params = {}, timeoutMs = REQUEST_TIMEOUT_MS) {
    if (!codexProcess) return Promise.reject(new Error("Codex app-server não está disponível."));
    if (pendingRpc.size >= bridgeAuth.limit('CODEX_PENDING_RPCS', 128)) return Promise.reject(new Error('Codex RPC quota exceeded'));
    const client = actionContext.getStore();
    if (client) assertClient(client);
    const id = nextRpcId++;
    return new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
            pendingRpc.delete(id);
            reject(new Error(`Tempo limite excedido em ${method}.`));
        }, timeoutMs);
        pendingRpc.set(id, { method, params, resolve, reject, timer, client });
        try {
            sendCodex({ method, id, params });
        } catch (error) {
            clearTimeout(timer);
            pendingRpc.delete(id);
            reject(error);
        }
    }).then(result => { if (client) assertClient(client); return result; });
}

function notification(method, params = {}) {
    sendCodex({ method, params });
}

function rejectPending(error) {
    for (const pending of pendingRpc.values()) {
        clearTimeout(pending.timer);
        pending.reject(error);
    }
    pendingRpc.clear();
    pendingServerRequests.clear();
}

function findThreadId(message) {
    const params = message && message.params;
    return params?.threadId || params?.thread?.id || null;
}

function containsHttpStatus(value, expected) {
    if (!value || typeof value !== "object") return false;
    if (value.httpStatusCode === expected) return true;
    return Object.values(value).some((item) => containsHttpStatus(item, expected));
}

function containsAuthenticationRejection(value) {
    const text = typeof value === "string" ? value : JSON.stringify(value || {});
    return /(?:HTTP(?: error)?:?\s*|status\D*)(?:401|403)\b/i.test(text)
        || text.includes("rejected_by_access_enforcement");
}

function ownersForThread(threadId) {
    if (!threadId) return new Set();
    return threadOwners.get(threadId) || new Set();
}

function rememberThread(client, thread, workspace) {
    const threadId = thread?.id;
    if (!threadId) return;
    if (!threadOwners.has(threadId)) threadOwners.set(threadId, new Set());
    threadScope.require(threadId, client.authSession);
    threadOwners.get(threadId).add(client);
    threadWorkspaces.set(threadId, workspace);
    threadSessions.set(threadId, client.authSession);
    if (turnContexts.has(threadId)) turnContexts.get(threadId).detachedAt = null;
    const active = Array.isArray(thread.turns)
        ? thread.turns.find((turn) => turn.status === "inProgress")
        : null;
    if (active?.id) activeTurns.set(threadId, active.id);
}

function responseForServerRequest(record, payload) {
    const method = record.method;
    if (method === "item/commandExecution/requestApproval" || method === "item/fileChange/requestApproval") {
        const allowed = new Set(["accept", "acceptForSession", "decline", "cancel"]);
        const decision = allowed.has(payload.decision) ? payload.decision : "decline";
        return { decision };
    }

    if (method === "item/tool/requestUserInput") {
        const answers = {};
        const source = payload.answers && typeof payload.answers === "object" ? payload.answers : {};
        for (const [questionId, answer] of Object.entries(source)) {
            const list = Array.isArray(answer) ? answer : [answer];
            answers[questionId] = {
                answers: list.map((item) => String(item).trim()).filter(Boolean).slice(0, 3),
            };
        }
        return { answers };
    }

    if (method === "item/permissions/requestApproval") {
        if (payload.decision !== "accept") return { permissions: {}, scope: "turn" };
        const requested = record.params?.permissions || {};
        const workspace = threadWorkspaces.get(record.params?.threadId);
        const granted = {};

        if (requested.network?.enabled === true) granted.network = { enabled: true };

        const reads = Array.isArray(requested.fileSystem?.read)
            ? requested.fileSystem.read.filter((entry) => workspace && isInside(workspace, path.resolve(entry)))
            : [];
        const writes = Array.isArray(requested.fileSystem?.write)
            ? requested.fileSystem.write.filter((entry) => workspace && isInside(workspace, path.resolve(entry)))
            : [];
        if (reads.length || writes.length) granted.fileSystem = { read: reads, write: writes };

        return {
            permissions: granted,
            scope: payload.scope === "session" ? "session" : "turn",
        };
    }

    if (method === "mcpServer/elicitation/request") {
        return { action: "cancel", content: null };
    }

    throw new Error("Tipo de aprovação não suportado pelo File Manager.");
}

function autoDeclineServerRequest(message) {
    const method = message.method;
    let result;
    if (method === "item/commandExecution/requestApproval" || method === "item/fileChange/requestApproval") {
        result = { decision: "cancel" };
    } else if (method === "item/tool/requestUserInput") {
        result = { answers: {} };
    } else if (method === "item/permissions/requestApproval") {
        result = { permissions: {}, scope: "turn" };
    } else if (method === "mcpServer/elicitation/request") {
        result = { action: "cancel", content: null };
    } else {
        result = { decision: "cancel" };
    }
    try {
        sendCodex({ id: message.id, result });
    } catch {
        // The app-server is already unavailable.
    }
}

function handleCodexMessage(message) {
    if (Object.hasOwn(message, "id") && !message.method) {
        const pending = pendingRpc.get(message.id);
        if (!pending) return;
        pendingRpc.delete(message.id);
        clearTimeout(pending.timer);
        if (pending.cancelled) {
            if (pending.method === 'turn/start' && message.result?.turn?.id) {
                rpc('turn/interrupt', {threadId: pending.params.threadId, turnId: message.result.turn.id}).catch(() => {});
            }
            return;
        }
        if (message.error) {
            const error = new Error(message.error.message || `Falha em ${pending.method}.`);
            error.code = message.error.code;
            pending.reject(error);
        } else {
            pending.resolve(message.result);
        }
        return;
    }

    if (Object.hasOwn(message, "id") && message.method) {
        const threadId = findThreadId(message);
        const owners = [...ownersForThread(threadId)].filter((client) => client.readyState === WebSocket.OPEN);
        if (!owners.length) {
            autoDeclineServerRequest(message);
            return;
        }

        const owner = owners[0];
        const timer = setTimeout(() => {
            const record = pendingServerRequests.get(message.id);
            if (!record) return;
            pendingServerRequests.delete(message.id);
            autoDeclineServerRequest(message);
        }, 10 * 60_000);
        pendingServerRequests.set(message.id, {
            owner,
            method: message.method,
            params: message.params || {},
            timer,
        });
        sendClient(owner, {
            type: "server.request",
            serverRequestId: message.id,
            method: message.method,
            params: message.params || {},
        });
        return;
    }

    if (!message.method) return;
    const threadId = findThreadId(message);
    const authenticationRejected = message.method === "error"
        && (containsHttpStatus(message.params?.error, 401)
            || containsHttpStatus(message.params?.error, 403)
            || containsAuthenticationRejection(message.params?.error));
    if (authenticationRejected) {
        codexReady = false;
        if (codexAuthMode === "access-token") {
            accessTokenRejected = true;
            preparedCodexEnvironment = null;
            message.params.error.message = "O token de acesso do workspace foi recusado. Tentando recuperar com a sessão ChatGPT local.";
            setImmediate(() => codexProcess?.kill("SIGTERM"));
        } else {
            message.params.error.message = "A sessão do Codex foi recusada. Execute `codex login` como o usuário do serviço e reinicie o FileManager.";
        }
        broadcastStatus("error", message.params.error.message);
    }
    if (message.method === "turn/started" && threadId && message.params?.turn?.id) {
        activeTurns.set(threadId, message.params.turn.id);
    }
    if (message.method === "turn/completed" && threadId) {
        turnContexts.get(threadId)?.release(); turnContexts.delete(threadId);
        activeTurns.delete(threadId);
    }
    if (message.method === "thread/tokenUsage/updated" && threadId && message.params?.tokenUsage) {
        threadTokenUsage.set(threadId, message.params.tokenUsage);
    }
    if (["thread/archived", "thread/deleted"].includes(message.method) && threadId) {
        threadTokenUsage.delete(threadId);
    }
    for (const owner of ownersForThread(threadId)) {
        sendClient(owner, { type: "event", method: message.method, params: message.params || {} });
    }
}

async function initializeCodex() {
    await rpc("initialize", {
        clientInfo: { name: "lotus_filemanager", title: "Lotus File Manager", version: "0.1.0" },
        capabilities: { experimentalApi: true },
    });
    notification("initialized", {});
    await rpc("account/read", { refreshToken: false });
    if (codexAuthMode === "access-token" && accessTokenRejected) {
        throw new Error("O token do workspace foi recusado; alternando para a sessão ChatGPT local.");
    }
    codexReady = true;
    restartAttempt = 0;
    const source = codexAuthMode === "access-token" ? "token do workspace" : "sessão ChatGPT local";
    broadcastStatus("ready", `Codex conectado pela ${source}.`);
    log(`Codex app-server inicializado com ${source}.`);
}

function scheduleCodexRestart() {
    if (stopping) return;
    const delays = [1_000, 2_000, 5_000, 10_000, 30_000];
    const delay = delays[Math.min(restartAttempt++, delays.length - 1)];
    broadcastStatus("restarting", `Codex indisponível; nova tentativa em ${Math.ceil(delay / 1000)}s.`);
    clearTimeout(restartTimer);
    restartTimer = setTimeout(() => {
        restartTimer = null;
        void startCodex();
    }, delay);
}

async function startCodex() {
    if (stopping || codexProcess || codexStarting) return;
    codexStarting = true;
    codexReady = false;
    const title = process.execArgv.find(arg => arg.startsWith('--title='));
    const label = title?.slice('--title='.length).split(' ')[0];
    let executable, entry;
    try {
        executable = findCodexBinary();
        entry = label ? fs.realpathSync(executable) : executable;
    } catch (error) {
        log(error.message);
        broadcastStatus("error", error.message);
        codexStarting = false;
        scheduleCodexRestart();
        return;
    }
    const managedPaths = [
        path.join(ROOT, ".runtime", "node", "bin"),
        path.join(ROOT, ".runtime", "codex", "bin"),
        process.env.PATH || "",
    ].filter(Boolean).join(path.delimiter);
    let codexEnv;
    try {
        codexEnv = await prepareCodexEnvironment(executable, managedPaths);
    } catch (error) {
        log(error.message);
        broadcastStatus("error", error.message);
        codexStarting = false;
        scheduleCodexRestart();
        return;
    }
    if (stopping) {
        codexStarting = false;
        return;
    }
    const args = ["app-server", "--listen", "stdio://"];
    const nodeLauncher = label && entry.endsWith(".js");
    if (nodeLauncher) args.unshift("--title=" + label, entry);
    codexProcess = spawn(nodeLauncher ? process.execPath : executable, args, {
        argv0: label,
        cwd: ROOT,
        env: codexEnv,
        stdio: ["pipe", "pipe", "pipe"],
    });
    codexStarting = false;

    const current = codexProcess;
    let outputBuffer = '';
    current.stdout.setEncoding('utf8');
    current.stdout.on('data', chunk => {
        outputBuffer += chunk;
        if (Buffer.byteLength(outputBuffer) > bridgeAuth.limit('CODEX_BUFFER_BYTES', 8388608)) {
            log('Codex output buffer exceeded'); current.kill('SIGTERM'); return;
        }
        let newline;
        while ((newline = outputBuffer.indexOf('\n')) >= 0) {
            const line = outputBuffer.slice(0, newline); outputBuffer = outputBuffer.slice(newline + 1);
            try { handleCodexMessage(JSON.parse(line)); }
            catch { log('Invalid app-server message'); }
        }
    });
    current.stderr.on("data", (chunk) => {
        const text = redact(chunk).trim();
        if (text && codexAuthMode === "access-token" && !accessTokenRejected
            && containsAuthenticationRejection(text)) {
            accessTokenRejected = true;
            preparedCodexEnvironment = null;
            codexReady = false;
            log("O token do workspace foi recusado pelo backend; alternando para a sessão ChatGPT local.");
            broadcastStatus("restarting", "Token do workspace recusado; reconectando pela sessão ChatGPT local.");
            current.kill("SIGTERM");
            return;
        }
        if (text) log(text.slice(0, 2000));
    });
    current.on("error", (error) => log(`Não foi possível iniciar Codex: ${error.message}`));
    current.on("close", (code, signal) => {
        if (codexProcess !== current) return;
        codexProcess = null;
        codexReady = false;
        rejectPending(new Error("Codex app-server foi encerrado."));
        log(`Codex app-server encerrou (code=${code ?? "null"}, signal=${signal ?? "none"}).`);
        scheduleCodexRestart();
    });

    initializeCodex().catch((error) => {
        log(`Falha ao inicializar Codex: ${error.message}`);
        broadcastStatus("error", error.message);
        current.kill("SIGTERM");
    });
}

function requireThread(client, threadId) {
    threadScope.require(threadId, client.authSession);
    if (typeof threadId !== "string" || !threadOwners.get(threadId)?.has(client)) {
        throw new Error("Conversa do Codex inválida para esta conexão.");
    }
    return threadWorkspaces.get(threadId);
}

function checkTurnRate(client) {
    const now = Date.now();
    client.turnStarts = (client.turnStarts || []).filter((time) => now - time < 60_000);
    if (client.turnStarts.length >= TURN_LIMIT_PER_MINUTE) {
        throw new Error("Muitas tarefas iniciadas em pouco tempo. Aguarde um minuto.");
    }
    client.turnStarts.push(now);
}

function textInput(value) {
    const text = typeof value === "string" ? value.trim() : "";
    if (!text) throw new Error("Digite uma tarefa para o Codex.");
    if (text.length > MAX_PROMPT_CHARS) throw new Error("A tarefa ultrapassa o limite de 64 KiB.");
    return [{ type: "text", text }];
}

function permissionMode(message) {
    const mode = typeof message.permissionMode === "string" ? message.permissionMode.trim() : "agent";
    if (!Object.hasOwn(PERMISSION_MODES, mode)) {
        throw new Error("Modo de permissão do Codex inválido.");
    }
    return mode;
}

function threadPolicy(message) {
    const policy = PERMISSION_MODES[permissionMode(message)];
    return {
        approvalPolicy: policy.approvalPolicy,
        sandbox: policy.sandbox,
    };
}

function turnPolicy(workspace, message) {
    const mode = permissionMode(message);
    const policy = PERMISSION_MODES[mode];
    let sandboxPolicy;
    if (mode === "read-only") {
        sandboxPolicy = { type: "readOnly", networkAccess: false };
    } else if (mode === "agent-full") {
        sandboxPolicy = { type: "dangerFullAccess" };
    } else {
        sandboxPolicy = {
            type: "workspaceWrite",
            writableRoots: [workspace],
            networkAccess: false,
        };
    }

    return {
        cwd: workspace,
        approvalPolicy: policy.approvalPolicy,
        sandboxPolicy,
    };
}

function modelPreferences(message) {
    const model = typeof message.model === "string" ? message.model.trim() : "";
    const reasoningEffort = typeof message.reasoningEffort === "string"
        ? message.reasoningEffort.trim().toLowerCase()
        : "";
    if (model && (!/^[a-z0-9][a-z0-9._:+-]{0,127}$/i.test(model))) {
        throw new Error("Modelo do Codex inválido.");
    }
    if (reasoningEffort && !/^[a-z][a-z0-9_-]{0,31}$/i.test(reasoningEffort)) {
        throw new Error("Nível de raciocínio do Codex inválido.");
    }
    return { model: model || null, reasoningEffort: reasoningEffort || null };
}

function threadPreferenceOverrides(message) {
    const preferences = modelPreferences(message);
    const overrides = {};
    if (preferences.model) overrides.model = preferences.model;
    if (preferences.reasoningEffort) {
        overrides.config = { model_reasoning_effort: preferences.reasoningEffort };
    }
    return overrides;
}

async function applyThreadPreferences(threadId, message) {
    const preferences = modelPreferences(message);
    if (!preferences.model && !preferences.reasoningEffort) return null;
    return rpc("thread/settings/update", {
        threadId,
        model: preferences.model,
        effort: preferences.reasoningEffort,
    });
}

function assertClient(client) {
    if (client.readyState !== WebSocket.OPEN || !bridgeAuth.valid(client.authSession, 'admin')) throw new Error('Session expired');
}

async function performAction(client, message) {
    assertClient(client);
    if (!codexReady && !["health", "file.resolve"].includes(message.action)) {
        throw new Error("Codex ainda não está pronto.");
    }
    const action = message.action;

    if (action === "health") {
        return {
            ready: codexReady,
            tokenConfigured: Boolean(process.env.CODEX_ACCESS_TOKEN?.trim()),
            authMode: codexAuthMode,
        };
    }

    if (action === "model.list") {
        return rpc("model/list", { limit: 100, includeHidden: false });
    }

    if (action === "thread.list") {
        const result = await rpc("thread/list", {
            limit: 200,
            sortKey: "updated_at",
            sortDirection: "desc",
            // Threads opened through this embedded app-server are persisted as
            // `vscode` by current Codex releases. Keep `appServer` too so the
            // history remains compatible if Codex starts using that source.
            sourceKinds: ["vscode", "appServer"],
        });
        return {...result, data: (result?.data || []).filter(thread => threadScope.allows(thread.id, client.authSession))};
    }

    if (action === "thread.start") {
        const workspace = resolveWorkspace(message.workspace);
        const result = await rpc("thread/start", {
            cwd: workspace,
            ...threadPolicy(message),
            serviceName: "lotus_filemanager",
            ...threadPreferenceOverrides(message),
        });
        threadScope.claim(result?.thread?.id, client.authSession);
        rememberThread(client, result?.thread, workspace);
        return result;
    }

    if (action === "thread.resume") {
        threadScope.require(message.threadId, client.authSession);
        const workspace = resolveWorkspace(message.workspace);
        const result = await rpc("thread/resume", {
            threadId: message.threadId,
            cwd: workspace,
            ...threadPolicy(message),
            ...threadPreferenceOverrides(message),
        });
        rememberThread(client, result?.thread, workspace);
        return result;
    }

    if (action === "thread.read") {
        requireThread(client, message.threadId);
        const result = await rpc("thread/read", { threadId: message.threadId, includeTurns: true });
        return { ...result, tokenUsage: threadTokenUsage.get(message.threadId) || null };
    }

    if (action === "file.resolve") {
        const workspace = requireThread(client, message.threadId);
        // Codifica o caminho para que publicPayload não o converta em um caminho
        // relativo antes de ele chegar ao editor. O navegador o decodifica após
        // esta validação de pertencimento ao workspace.
        return { editorPath: encodeURIComponent(resolveEditorFile(workspace, message.filePath)) };
    }

    if (action === "thread.rename") {
        requireThread(client, message.threadId);
        const name = typeof message.name === "string" ? message.name.trim() : "";
        if (!name) throw new Error("Digite um nome para a conversa.");
        if (name.length > 120) throw new Error("O nome da conversa deve ter no máximo 120 caracteres.");
        await rpc("thread/name/set", { threadId: message.threadId, name });
        return { threadId: message.threadId, name };
    }

    if (action === "thread.archive") {
        requireThread(client, message.threadId);
        const result = await rpc("thread/archive", { threadId: message.threadId });
        threadOwners.delete(message.threadId);
        threadWorkspaces.delete(message.threadId);
        activeTurns.delete(message.threadId);
        threadTokenUsage.delete(message.threadId);
        return result;
    }

    if (action === "turn.start") {
        const previousWorkspace = requireThread(client, message.threadId);
        const workspace = message.workspace === undefined
            ? previousWorkspace
            : resolveWorkspace(message.workspace);
        if (activeTurns.has(message.threadId) || turnContexts.has(message.threadId)) throw new Error("Esta conversa já possui uma tarefa ativa.");
        checkTurnRate(client);
        threadWorkspaces.set(message.threadId, workspace);
        const releaseTurn = bridgeAuth.acquire('CODEX_TURNS', client.authSession, 4, 16);
        if (!releaseTurn) throw new Error('Codex turn quota exceeded');
        turnContexts.set(message.threadId, {release: releaseTurn, session: client.authSession, detachedAt: null});
        threadSessions.set(message.threadId, client.authSession);
        try {
        await applyThreadPreferences(message.threadId, message);
        assertClient(client);
        const result = await rpc("turn/start", {
            threadId: message.threadId,
            input: textInput(message.text),
            ...turnPolicy(workspace, message),
        });
        if (result?.turn?.id) activeTurns.set(message.threadId, result.turn.id);
        else { releaseTurn(); turnContexts.delete(message.threadId); }
        return result;
        } catch (error) { releaseTurn(); turnContexts.delete(message.threadId); throw error; }
    }

    if (action === "thread.settings.update") {
        requireThread(client, message.threadId);
        const result = await applyThreadPreferences(message.threadId, message);
        return { applied: Boolean(result), preferences: modelPreferences(message) };
    }

    if (action === "turn.steer") {
        requireThread(client, message.threadId);
        const turnId = activeTurns.get(message.threadId);
        if (!turnId) throw new Error("Não existe tarefa ativa para orientar.");
        return rpc("turn/steer", {
            threadId: message.threadId,
            expectedTurnId: turnId,
            input: textInput(message.text),
        });
    }

    if (action === "turn.interrupt") {
        requireThread(client, message.threadId);
        const turnId = activeTurns.get(message.threadId);
        if (!turnId) throw new Error("Não existe tarefa ativa para interromper.");
        return rpc("turn/interrupt", { threadId: message.threadId, turnId });
    }

    if (action === "server.respond") {
        const record = pendingServerRequests.get(message.serverRequestId);
        if (!record || record.owner !== client) throw new Error("A solicitação já expirou ou não pertence a esta sessão.");
        const result = responseForServerRequest(record, message);
        clearTimeout(record.timer);
        pendingServerRequests.delete(message.serverRequestId);
        sendCodex({ id: message.serverRequestId, result });
        return { resolved: true };
    }

    throw new Error("Ação do Codex não permitida.");
}

const server = http.createServer((request, response) => {
    if (request.url === "/healthz" || request.url === "/readyz") {
        const readyProbe = request.url === "/readyz";
        response.writeHead(readyProbe && !codexReady ? 503 : 200, { "Content-Type": "application/json" });
        response.end(JSON.stringify({ running: true, ready: codexReady }));
        return;
    }
    response.writeHead(404).end();
});

const wsServer = new WebSocketServer({ noServer: true, maxPayload: MAX_MESSAGE_BYTES });

server.on("upgrade", (request, socket, head) => {
    const remote = request.socket.remoteAddress || "";
    const loopback = remote === "127.0.0.1" || remote === "::1" || remote === "::ffff:127.0.0.1";
    if (request.url !== "/agent" || !loopback || !bridgeAuth.allowed(request, request.headers["x-filemanager-session"], 'admin')) {
        socket.write("HTTP/1.1 403 Forbidden\r\n\r\n");
        socket.destroy();
        return;
    }
    wsServer.handleUpgrade(request, socket, head, (client) => wsServer.emit("connection", client, request));
});

wsServer.on("connection", (client, request) => {
    client.authSession = request.headers["x-filemanager-session"];
    clients.add(client);
    client.isAlive = true;
    sendClient(client, {
        type: "status",
        status: codexReady ? "ready" : "starting",
        message: codexReady
            ? `Codex conectado pela ${codexAuthMode === "access-token" ? "token do workspace" : "sessão ChatGPT local"}.`
            : "Inicializando Codex...",
    });

    client.on("pong", () => { client.isAlive = true; });
    client.on("error", (error) => {
        log(`Conexão WebSocket inválida encerrada: ${error.message}`);
        if (client.readyState !== WebSocket.CLOSED) client.terminate();
    });
    client.on("message", async (raw) => {
        let message;
        const release = bridgeAuth.acquire('CODEX_REQUESTS', client.authSession, 4, 32);
        if (!release) { sendClient(client, {type: 'response', ok: false, error: 'Codex request quota exceeded'}); return; }
        try {
            if (!bridgeAuth.valid(client.authSession, 'admin')) { client.close(1008, "Session expired"); return; }
            if (raw.length > MAX_MESSAGE_BYTES) throw new Error("Mensagem muito grande.");
            message = JSON.parse(raw.toString("utf8"));
            if (!message || typeof message !== "object" || typeof message.action !== "string") {
                throw new Error("Mensagem inválida.");
            }
            const data = await actionContext.run(client, () => performAction(client, message));
            sendClient(client, {
                type: "response",
                requestId: message.requestId || null,
                action: message.action,
                ok: true,
                data,
            });
        } catch (error) {
            sendClient(client, {
                type: "response",
                requestId: message?.requestId || null,
                action: message?.action || null,
                ok: false,
                error: error.message || "Falha ao processar a solicitação.",
            });
        } finally { release(); }
    });

    client.on("close", () => {
        clients.delete(client);
        for (const [threadId, owners] of threadOwners) {
            owners.delete(client);
            if (!owners.size && turnContexts.has(threadId)) turnContexts.get(threadId).detachedAt = Date.now();
        }
        for (const [id, record] of pendingServerRequests.entries()) {
            if (record.owner !== client) continue;
            clearTimeout(record.timer);
            pendingServerRequests.delete(id);
            autoDeclineServerRequest({ id, method: record.method, params: record.params });
        }
    });
});

function revokeClient(client) {
    for (const [id, record] of pendingRpc) if (record.client === client) {
        record.cancelled = true; record.reject(new Error('Session expired'));
    }
    for (const [threadId, owners] of threadOwners) {
        if (!owners.has(client)) continue;
        const turnId = activeTurns.get(threadId);
        if (turnId) rpc('turn/interrupt', {threadId, turnId}).catch(() => {});
        owners.delete(client);
    }
    client.close(1008, 'Session expired');
}
const authTimer = setInterval(() => {
    for (const client of clients) if (!bridgeAuth.valid(client.authSession, 'admin')) revokeClient(client);
    for (const [threadId, turnId] of activeTurns) {
        const session = threadSessions.get(threadId);
        const context = turnContexts.get(threadId);
        if (!session) continue;
        if (!bridgeAuth.valid(session, 'admin') || (context?.detachedAt && Date.now() - context.detachedAt > bridgeAuth.limit('CODEX_DETACH_MS', 300000))) {
            activeTurns.delete(threadId); context?.release(); turnContexts.delete(threadId);
            rpc('turn/interrupt', {threadId, turnId}).catch(() => {});
        }
    }
}, 500);
authTimer.unref();

const heartbeat = setInterval(() => {
    for (const client of clients) {
        if (!bridgeAuth.valid(client.authSession, 'admin') || !client.isAlive) {
            client.terminate();
            continue;
        }
        client.isAlive = false;
        client.ping();
    }
}, 30_000);

async function shutdown(signal, exitCode = 0) {
    if (stopping) return;
    stopping = true;
    log(`Encerrando após ${signal}.`);
    clearInterval(heartbeat);
    clearTimeout(restartTimer);
    rejectPending(new Error("Codex Agent está encerrando."));
    for (const record of pendingServerRequests.values()) clearTimeout(record.timer);
    pendingServerRequests.clear();
    for (const client of clients) client.close(1001, "Serviço reiniciado");
    const children = new Set(commandProcesses);
    if (codexProcess) children.add(codexProcess);
    const closed = new Promise(resolve => server.close(resolve));
    const exited = [...children].map(child => new Promise(resolve => {
        if (child.exitCode !== null || child.signalCode !== null) return resolve();
        child.once("close", resolve);
        child.kill("SIGTERM");
    }));
    // A stuck child must not outlive its owner. Keep this deadline referenced
    // until both the listening socket and every child have actually closed.
    const deadline = setTimeout(() => {
        for (const client of clients) client.terminate();
        for (const child of children) {
            if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
        }
    }, 3_000);
    await Promise.all([closed, ...exited]);
    clearTimeout(deadline);
    process.exit(exitCode);
}

process.on("SIGINT", () => shutdown("SIGINT"));
process.on("SIGTERM", () => shutdown("SIGTERM"));
process.on("uncaughtException", (error) => {
    log(`Erro não tratado: ${error.stack || error.message}`);
    void shutdown("uncaughtException", 1);
});
process.on("unhandledRejection", (error) => log(`Promise rejeitada: ${error?.stack || error}`));

server.listen(PORT, HOST, () => {
    log(`Bridge ouvindo em ws://${HOST}:${PORT}/agent.`);
    void startCodex();
});
