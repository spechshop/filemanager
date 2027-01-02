#!/usr/bin/env bash

# Web terminals and cron may inherit an incomplete PATH.
for fm_system_bin in /usr/local/bin /usr/bin /bin /usr/local/sbin /usr/sbin /sbin; do
    case ":${PATH:-}:" in *":$fm_system_bin:"*) ;; *) PATH="${PATH:+$PATH:}$fm_system_bin" ;; esac
done
unset fm_system_bin
export PATH
# =====================================================================
# installer.sh - Instalação resiliente do FileManager
# Objetivo: concluir a instalação 100% mesmo quando comandos que exigem
# privilégios (sudo/root) falham. Sempre tenta a melhor alternativa
# disponível (fallbacks em cascata) e NUNCA aborta por causa de uma
# falha isolada.
# =====================================================================

# Não usamos "set -e": queremos sobreviver a falhas e seguir com fallbacks.
set +e

# Reinstalling from the FileManager's own PTY would kill the installer when
# install-supervision stops the service. Hand off the ENTIRE installation to
# an independent transient systemd unit before doing any mutable work.
INSTALLER_ENTRY="$(readlink -f -- "${BASH_SOURCE[0]}" 2>/dev/null)"
if [ -n "$INSTALLER_ENTRY" ] && [ -f "$(dirname "$INSTALLER_ENTRY")/scripts/install-detach.sh" ]; then
    source "$(dirname "$INSTALLER_ENTRY")/scripts/install-detach.sh" || exit 1
    INSTALLER_CGROUP="$(fm_installer_process_cgroup 2>/dev/null)"
    if [ -n "$INSTALLER_CGROUP" ]; then
        fm_installer_dispatch "$INSTALLER_ENTRY" "$INSTALLER_CGROUP" "$@"
        INSTALLER_DISPATCH_RESULT=$?
        case "$INSTALLER_DISPATCH_RESULT" in
            0) exit 0 ;;
            1) exit 1 ;;
        esac
    fi
fi
unset INSTALLER_ENTRY INSTALLER_CGROUP INSTALLER_DISPATCH_RESULT

# An existing checkout can upgrade supervision without system packages,
# token generation or application migrations, even when invoked from elsewhere.
if [ "${1:-}" = --supervision-only ]; then
    INSTALLER_SOURCE="$(readlink -f -- "${BASH_SOURCE[0]}")" || exit 1
    cd -- "$(dirname -- "$INSTALLER_SOURCE")" || exit 1
fi

# Toda a instalação deve poder rodar sem interação no terminal.
export DEBIAN_FRONTEND=noninteractive
export COMPOSER_NO_INTERACTION=1

# ---------------------------------------------------------------------
# Logs
# ---------------------------------------------------------------------
log()  { printf '\033[1;34m[installer]\033[0m %s\n' "$*"; }
ok()   { printf '\033[1;32m[installer][ok]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[installer][aviso]\033[0m %s\n' "$*" >&2; }
err()  { printf '\033[1;31m[installer][erro]\033[0m %s\n' "$*" >&2; }

# ---------------------------------------------------------------------
# 1) Detecção de privilégios: root direto, sudo funcional, ou usuário
# ---------------------------------------------------------------------
IS_ROOT=0
[ "$(id -u 2>/dev/null)" = "0" ] && IS_ROOT=1

SUDO=""
if [ "$IS_ROOT" -ne 1 ]; then
    if command -v sudo >/dev/null 2>&1; then
        if sudo -n true 2>/dev/null; then
            SUDO="sudo -n"
        else
            warn "sudo sem senha indisponível. Seguindo em modo usuário (sem perguntas)."
        fi
    else
        warn "Comando sudo não encontrado. Seguindo em modo usuário (sem root)."
    fi
fi

# run_priv: executa com privilégios quando possível; caso contrário tenta
# executar mesmo assim. Nunca aborta o script.
run_priv() {
    if [ "$IS_ROOT" -eq 1 ]; then
        "$@"
    elif [ -n "$SUDO" ]; then
        $SUDO "$@"
    else
        "$@"
    fi
}

# Usuário que executará o FileManager. Quando o instalador tiver sido chamado
# via sudo, preservamos o usuário original em vez de subir o serviço como root.
FILEMANAGER_USER="$(id -un 2>/dev/null)"
if [ "$IS_ROOT" -eq 1 ] && [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ] \
    && id "$SUDO_USER" >/dev/null 2>&1; then
    FILEMANAGER_USER="$SUDO_USER"
fi

if [ -n "${FILEMANAGER_SERVICE_USER:-}" ]; then
    id "$FILEMANAGER_SERVICE_USER" >/dev/null 2>&1 || { err "FILEMANAGER_SERVICE_USER deve identificar uma conta existente."; exit 1; }
    FILEMANAGER_USER="$FILEMANAGER_SERVICE_USER"
fi

# ---------------------------------------------------------------------
# 2) Diretório de binários do usuário (fallback quando não há root)
# ---------------------------------------------------------------------
resolve_user_home() {
    local user="$1" resolved=""

    if command -v getent >/dev/null 2>&1; then
        resolved="$(getent passwd "$user" 2>/dev/null | awk -F: 'NR == 1 { print $6 }')"
    fi
    if [ -z "$resolved" ] && [ -r /etc/passwd ]; then
        resolved="$(awk -F: -v account="$user" '$1 == account { print $6; exit }' /etc/passwd 2>/dev/null)"
    fi
    [ -n "$resolved" ] && printf '%s\n' "$resolved"
}

# Alguns painéis de hospedagem executam processos do usuário com HOME=/root.
# Recalcular a home pela conta evita que Git, Killport, node-gyp, Composer e
# micromamba tentem ler ou criar arquivos privados do root.
ACCOUNT_HOME="$(resolve_user_home "$FILEMANAGER_USER")"
if [ -n "$ACCOUNT_HOME" ] && mkdir -p "$ACCOUNT_HOME" 2>/dev/null && [ -w "$ACCOUNT_HOME" ]; then
    export HOME="$ACCOUNT_HOME"
elif [ -n "${HOME:-}" ] && mkdir -p "$HOME" 2>/dev/null && [ -w "$HOME" ]; then
    export HOME
else
    FALLBACK_HOME="$(pwd -P)/.filemanager-user-$(id -u 2>/dev/null)"
    if ! mkdir -p "$FALLBACK_HOME" 2>/dev/null || [ ! -w "$FALLBACK_HOME" ]; then
        err "Não foi possível preparar um diretório pessoal gravável para a instalação."
        exit 1
    fi
    chmod 700 "$FALLBACK_HOME" 2>/dev/null
    export HOME="$FALLBACK_HOME"
    warn "A home da conta não foi encontrada; usando $HOME durante a instalação."
fi

# Corrige também variáveis XDG herdadas de root. Mantemos caminhos personalizados
# quando eles são graváveis para não alterar configurações válidas do usuário.
if [ -z "${XDG_CONFIG_HOME:-}" ] \
    || ! mkdir -p "$XDG_CONFIG_HOME" 2>/dev/null \
    || [ ! -w "$XDG_CONFIG_HOME" ]; then
    export XDG_CONFIG_HOME="$HOME/.config"
fi
if [ -z "${XDG_CACHE_HOME:-}" ] \
    || ! mkdir -p "$XDG_CACHE_HOME" 2>/dev/null \
    || [ ! -w "$XDG_CACHE_HOME" ]; then
    export XDG_CACHE_HOME="$HOME/.cache"
fi
mkdir -p "$XDG_CONFIG_HOME" "$XDG_CACHE_HOME" 2>/dev/null

LOCAL_BIN="$HOME/.local/bin"
mkdir -p "$LOCAL_BIN" 2>/dev/null
case ":$PATH:" in
    *":$LOCAL_BIN:"*) ;;
    *) export PATH="$LOCAL_BIN:$PATH" ;;
esac

if [ "${1:-}" = --supervision-only ]; then
    CURRENT_DIR="$(pwd -P)"
    CONTROL_SCRIPT="$CURRENT_DIR/filemanagerctl"
    [ -f "$CURRENT_DIR/server.php" ] && [ -f "$CONTROL_SCRIPT" ] || {
        err "Execute --supervision-only em um checkout existente do FileManager."; exit 1;
    }
    source "$CURRENT_DIR/scripts/install-php-runtime.sh" || exit 1
    PHP_BIN="$(fm_install_php "$CURRENT_DIR")" || exit 1
    # O controlador é interpretado por Bash; não exige bit executável ou chmod.
    # Keep the existing service account when root upgrades a managed checkout.
    if [ "$IS_ROOT" -eq 1 ] && [ -z "${FILEMANAGER_SERVICE_USER:-}" ] \
        && [ -d "$CURRENT_DIR/.runtime/supervision" ]; then
        EXISTING_OWNER="$(stat -c %u "$CURRENT_DIR/.runtime/supervision")"
        FILEMANAGER_USER="$(id -un "$EXISTING_OWNER")" || exit 1
    fi
    # shellcheck source=scripts/install-supervision.sh
    source "$CURRENT_DIR/scripts/install-supervision.sh"
    exit $?
fi

# ---------------------------------------------------------------------
# 3) Detecção do gerenciador de pacotes
# ---------------------------------------------------------------------
PM=""
for pm in apt-get apt dnf yum pacman zypper apk brew; do
    if command -v "$pm" >/dev/null 2>&1; then PM="$pm"; break; fi
done
[ -n "$PM" ] && log "Gerenciador de pacotes detectado: $PM" || warn "Nenhum gerenciador de pacotes conhecido encontrado."

pkg_update() {
    [ "$IS_ROOT" -ne 1 ] && [ -z "$SUDO" ] && return 0
    [ -z "$PM" ] && return 0
    case "$PM" in
        apt|apt-get) run_priv "$PM" update -y  2>/dev/null ;;
        dnf|yum)     run_priv "$PM" makecache -y 2>/dev/null ;;
        pacman)      run_priv pacman -Sy --noconfirm 2>/dev/null ;;
        zypper)      run_priv zypper --non-interactive refresh 2>/dev/null ;;
        apk)         run_priv apk update 2>/dev/null ;;
        brew)        brew update 2>/dev/null ;;
    esac
    return 0
}

# pkg_install <pacote apt> [pacote dnf] ... aceita nome padrão; usa o mesmo
# nome para todos, mas permite variação via segundo argumento opcional.
pkg_install() {
    local pkg="$1"
    [ "$IS_ROOT" -ne 1 ] && [ -z "$SUDO" ] && return 1
    [ -z "$PM" ] && { warn "Sem gerenciador de pacotes; não foi possível instalar '$pkg'."; return 1; }
    case "$PM" in
        apt|apt-get) run_priv "$PM" install -y "$pkg" ;;
        dnf|yum)     run_priv "$PM" install -y "$pkg" ;;
        pacman)      run_priv pacman -S --noconfirm "$pkg" ;;
        zypper)      run_priv zypper --non-interactive install "$pkg" ;;
        apk)         run_priv apk add "$pkg" ;;
        brew)        brew install "$pkg" ;;
    esac
}

# ensure_cmd <comando> [pacote]: garante que um comando exista, instalando-o
# se necessário. Retorna 0 se disponível ao final, 1 caso contrário.
ensure_cmd() {
    local cmd="$1"; local pkg="${2:-$1}"
    if command -v "$cmd" >/dev/null 2>&1; then
        return 0
    fi
    log "Comando '$cmd' ausente. Tentando instalar via '$pkg'..."
    pkg_install "$pkg" >/dev/null 2>&1
    if command -v "$cmd" >/dev/null 2>&1; then
        ok "'$cmd' instalado."
        return 0
    fi
    warn "Não foi possível instalar '$cmd'. Seguindo com fallbacks quando aplicável."
    return 1
}

# ---------------------------------------------------------------------
# 4) Download resiliente (curl -> wget)
# ---------------------------------------------------------------------
# Deve funcionar via pipe antes de o checkout e scripts/ existirem.
# Manter as mesmas proteções de scripts/secure-download.sh.
download() {
    # After obtaining a checkout, reuse the verified rootless/offline downloader.
    if [ -r "scripts/secure-download.sh" ]; then
        source "scripts/secure-download.sh" || return 1
        secure_download "$@"
        return $?
    fi
    local url="$1" output="$2" expected="${3:-}" status
    case "$url" in
        https://*)
            if command -v curl >/dev/null 2>&1; then
                curl --disable --no-insecure --proto '=https' --proto-redir '=https' --fail --location \
                    --connect-timeout 15 --max-time 600 --retry 2 --output "$output" "$url"
                status=$?
            elif command -v wget >/dev/null 2>&1; then
                wget --check-certificate=on --https-only --timeout=30 --tries=2 --output-document="$output" "$url"
                status=$?
            else
                return 1
            fi
            ;;
        file://*)
            [[ "$expected" =~ ^[a-fA-F0-9]{64}$ ]] || return 1
            cp -- "${url#file://}" "$output"
            status=$?
            ;;
        *) return 1 ;;
    esac
    if [ "$status" -ne 0 ]; then rm -f -- "$output"; return 1; fi
    if [ -n "$expected" ]; then
        [[ "$expected" =~ ^[a-fA-F0-9]{64}$ ]] \
            && printf '%s  %s\n' "$expected" "$output" | sha256sum --check --status \
            || { rm -f -- "$output"; return 1; }
    fi
}

# download_github_archive <owner/repo> <branch> <destination>
# Fallback para sistemas antigos onde o gerenciador de pacotes não consegue
# instalar Git. Extrai em diretório temporário e só então move para o destino.
download_github_archive() {
    local repository="$1" branch="$2" destination="$3"
    local repository_name archive_dir archive_file extracted_dir expected archive_url

    if ! command -v tar >/dev/null 2>&1; then
        ensure_cmd tar tar >/dev/null 2>&1 || return 1
    fi

    case "$repository" in
        spechshop/filemanager) expected="${FILEMANAGER_SOURCE_SHA256:-}" ;;
        spechshop/libspech) expected="${FILEMANAGER_LIBSPECH_SHA256:-}" ;;
        *) return 1 ;;
    esac
    [[ "$expected" =~ ^[a-fA-F0-9]{64}$ ]] || { warn "O fallback de arquivo requer SHA256 revisado para $repository."; return 1; }
    archive_url="https://github.com/$repository/archive/refs/heads/$branch.tar.gz"
    case "$repository" in
        spechshop/filemanager)
            [ -z "${FILEMANAGER_SOURCE_ARCHIVE:-}" ] || archive_url="file://${FILEMANAGER_SOURCE_ARCHIVE}"
            ;;
        spechshop/libspech)
            [ -z "${FILEMANAGER_LIBSPECH_ARCHIVE:-}" ] || archive_url="file://${FILEMANAGER_LIBSPECH_ARCHIVE}"
            ;;
    esac
    repository_name="${repository##*/}"
    archive_dir="$(mktemp -d "${TMPDIR:-/tmp}/filemanager-archive.XXXXXX" 2>/dev/null)" || return 1
    archive_file="$archive_dir/source.tar.gz"
    extracted_dir="$archive_dir/$repository_name-$branch"

    if ! download "$archive_url" "$archive_file" "$expected" \
        || ! tar -xzf "$archive_file" -C "$archive_dir" \
        || [ ! -d "$extracted_dir" ] \
        || ! mv -- "$extracted_dir" "$destination"; then
        rm -rf -- "$archive_dir"
        return 1
    fi

    rm -rf -- "$archive_dir"
    return 0
}

# ---------------------------------------------------------------------
# 5) Atualização do sistema e dependências básicas (best-effort)
# ---------------------------------------------------------------------
pkg_update
# upgrade é opcional; não deve travar a instalação
if [ "$IS_ROOT" -eq 1 ] || [ -n "$SUDO" ]; then
    case "$PM" in
        apt|apt-get) run_priv "$PM" upgrade -y 2>/dev/null ;;
    esac
fi

ensure_cmd git git
ensure_cmd screen screen
ensure_cmd python3 python3
# Ferramenta de download: pelo menos uma
command -v curl >/dev/null 2>&1 || command -v wget >/dev/null 2>&1 || ensure_cmd curl curl || ensure_cmd wget wget

# Killport is optional; installation is an operator/package-manager action.
command -v killport >/dev/null 2>&1 || warn "Killport opcional ausente; instale por uma origem revisada."


# npm/node básico: o runtime compatível definitivo é preparado depois do clone.
if ! command -v npm >/dev/null 2>&1; then
    pkg_install npm >/dev/null 2>&1 || pkg_install nodejs >/dev/null 2>&1 || pkg_install nodejs-npm >/dev/null 2>&1
fi

# ---------------------------------------------------------------------
# 6) Obter o código (clone idempotente)
# ---------------------------------------------------------------------
# Se já estivermos dentro do repositório (server.php presente), não clonamos.
if [ -f "server.php" ] && [ -f "composer.json" ]; then
    log "Repositório já presente no diretório atual. Pulando clone do filemanager."
elif [ -f "filemanager/server.php" ] && [ -f "filemanager/composer.json" ]; then
    log "Diretório 'filemanager' já existe. Reutilizando."
    cd filemanager || { err "Não foi possível entrar em 'filemanager'."; exit 1; }
else
    if [ -e "filemanager" ]; then
        err "O diretório 'filemanager' já existe, mas não contém uma instalação válida."
        exit 1
    fi

    FILEMANAGER_OBTAINED=0
    if command -v git >/dev/null 2>&1; then
        if env -u GIT_SSL_NO_VERIFY git -c http.sslVerify=true -c http.followRedirects=false clone --branch newterm --single-branch \
            https://github.com/spechshop/filemanager filemanager; then
            FILEMANAGER_OBTAINED=1
        else
            warn "Clone via Git falhou; tentando baixar o arquivo da branch newterm."
            rm -rf -- filemanager
        fi
    fi
    if [ "$FILEMANAGER_OBTAINED" -eq 0 ]; then
        log "Baixando o código do FileManager sem Git..."
        if download_github_archive spechshop/filemanager newterm filemanager; then
            FILEMANAGER_OBTAINED=1
            ok "Código do FileManager extraído."
        fi
    fi
    if [ "$FILEMANAGER_OBTAINED" -ne 1 ] \
        || [ ! -f "filemanager/server.php" ] \
        || [ ! -f "filemanager/composer.json" ]; then
        err "Não foi possível obter uma cópia válida do FileManager. Instalação interrompida."
        exit 1
    fi
    cd filemanager || { err "Não foi possível entrar em 'filemanager'."; exit 1; }
fi

# Nunca prossiga no diretório de onde o instalador foi chamado. Isso evita
# criar pcg, Composer e serviços inválidos em /root após uma falha de download.
if [ ! -f "server.php" ] || [ ! -f "composer.json" ] || [ ! -f "installer.sh" ]; then
    err "O diretório atual não é uma instalação válida do FileManager."
    exit 1
fi

# ---------------------------------------------------------------------
# 7) Runtime Node, dependências e Codex CLI
# ---------------------------------------------------------------------
# Atualiza apenas os scripts de runtime antes de uma reparação. Isso permite
# que uma segunda execução do instalador corrija instalações obtidas sem Git,
# sem sobrescrever configurações ou outros arquivos do FileManager.
# Runtime scripts are shipped with this reviewed checkout. Updates use the
# repository/package deployment, never unsigned scripts fetched at startup.

if [ -f "scripts/install-codex.sh" ]; then
    log "Preparando Node.js compatível, dependências e Codex CLI..."
    if bash scripts/install-codex.sh "$(pwd)"; then
        ok "Runtime Node.js, node-pty e Codex CLI preparados."
    else
        warn "O instalador automático do Codex falhou; use Configurações > Diagnóstico para tentar novamente."
    fi
elif command -v npm >/dev/null 2>&1; then
    warn "Instalador do Codex ausente; instalando somente as dependências Node."
    npm install || warn "npm install falhou (seguindo mesmo assim)."
else
    warn "npm indisponível; dependências Node não instaladas."
fi

# ---------------------------------------------------------------------
# 8) libspech (clone ou arquivo, obrigatório para iniciar o servidor)
# ---------------------------------------------------------------------
if [ -f "libspech/plugins/autoloader.php" ]; then
    log "libspech já presente. Pulando."
else
    if [ -e "libspech" ]; then
        err "O diretório 'libspech' existe, mas está incompleto."
        exit 1
    fi

    LIBSPECH_OBTAINED=0
    if command -v git >/dev/null 2>&1; then
        if env -u GIT_SSL_NO_VERIFY git -c http.sslVerify=true -c http.followRedirects=false clone --branch spech --single-branch \
            https://github.com/spechshop/libspech libspech; then
            LIBSPECH_OBTAINED=1
        else
            warn "Clone do libspech falhou; tentando baixar o arquivo da branch spech."
            rm -rf -- libspech
        fi
    fi
    if [ "$LIBSPECH_OBTAINED" -eq 0 ]; then
        log "Baixando libspech sem Git..."
        if download_github_archive spechshop/libspech spech libspech; then
            LIBSPECH_OBTAINED=1
            ok "libspech extraído."
        fi
    fi
    if [ "$LIBSPECH_OBTAINED" -ne 1 ] || [ ! -f "libspech/plugins/autoloader.php" ]; then
        err "Não foi possível obter o libspech. Instalação interrompida."
        exit 1
    fi
fi

# .env
[ -f ".env" ] || touch .env 2>/dev/null || warn "Não foi possível criar .env."

# ---------------------------------------------------------------------
# 9) Runtime PHP/Swoole isolado (pcg), sem substituir o PHP do sistema
# ---------------------------------------------------------------------
CURRENT_DIR="$(pwd -P)"
source "$CURRENT_DIR/scripts/install-php-runtime.sh" || exit 1
PHP_BIN="$(fm_install_php "$CURRENT_DIR")" || exit 1

# BEGIN installer token generation
generate_installer_token() {
    local output line token='' count=0
    if output=$(FILEMANAGER_INSTALLER_ROOT="$CURRENT_DIR" "$PHP_BIN" -r '
declare(strict_types=1);
ini_set("display_errors", "stderr");

try {
$root = getenv("FILEMANAGER_INSTALLER_ROOT");
if (!is_string($root) || $root === "") throw new RuntimeException("Project root unavailable");
require $root . "/plugins/Request/components/privateJson.php";

$tokenFile = getenv("FILEMANAGER_TOKENS_FILE");
if (!is_string($tokenFile) || $tokenFile === "") $tokenFile = $root . "/database/tokens.lotus";
elseif ($tokenFile[0] !== "/") $tokenFile = $root . "/" . $tokenFile;
$directory = dirname($tokenFile);
if (is_link($directory) || is_link($tokenFile) || is_link($tokenFile . ".lock")) throw new RuntimeException("Unsafe token store path");
if (!is_dir($directory) && !mkdir($directory, 0700, true) && !is_dir($directory)) throw new RuntimeException("Token store directory unavailable");
if (is_link($directory)) throw new RuntimeException("Unsafe token store directory");

$secret = null;
$expire = time() + 365 * 24 * 60 * 60;
\plugins\Request\privateJson::update($tokenFile, static function (array $tokens) use (&$secret, $expire): array {
    foreach ($tokens as $key => $record) {
        if (!is_string($key) || !is_array($record)) throw new RuntimeException("Invalid token store entry");
    }
    do { $secret = bin2hex(random_bytes(32)); } while (array_key_exists($secret, $tokens));
    $tokens[$secret] = [
        "nameClient" => "FileManager Installer",
        "expire" => $expire,
        "admin" => true,
        "terminal" => true,
    ];
    return $tokens;
});

if (!is_string($secret) || !chmod($tokenFile, 0600)) throw new RuntimeException("Token store permissions unavailable");
if (!chmod($tokenFile . ".lock", 0600)) throw new RuntimeException("Token lock permissions unavailable");
echo "\n", $secret, "\n";
} catch (Throwable $error) {
    exit(1);
}
'); then
        while IFS= read -r line; do
            if [[ "$line" =~ ^[a-f0-9]{64}$ ]]; then token="$line"; count=$((count + 1))
            elif [ -n "$line" ]; then printf '%s\n' "$line" >&2; fi
        done <<< "$output"
        [ "$count" = 1 ] || return 1
        printf '%s' "$token"
    else
        return 1
    fi
}
# END installer token generation

# ---------------------------------------------------------------------
# 10) Composer (garantir binário) e install com fallbacks
# ---------------------------------------------------------------------
export COMPOSER_ALLOW_SUPERUSER=1
if [ -z "${COMPOSER_HOME:-}" ] \
    || ! mkdir -p "$COMPOSER_HOME" 2>/dev/null \
    || [ ! -w "$COMPOSER_HOME" ]; then
    export COMPOSER_HOME="$HOME/.composer"
fi
mkdir -p "$COMPOSER_HOME" 2>/dev/null

# Sempre preparar um Composer local. O binário do sistema nunca participa do
# fluxo, nem mesmo como fallback quando o download falha.
COMPOSER_BIN="$CURRENT_DIR/composer"
COMPOSER_DOWNLOAD="$CURRENT_DIR/.composer-download.$$"
COMPOSER_READY=0
log "Baixando o Composer local..."
if [ "$(sha256sum "$COMPOSER_BIN" 2>/dev/null | cut -d' ' -f1)" = "7a2d379d5b8ffdaa028580ef26494c36d2feef4b178d3dd1473a4dbc5e17c8d6" ] \
    && "$PHP_BIN" "$COMPOSER_BIN" --version >/dev/null 2>&1; then
    COMPOSER_READY=1
elif download "https://getcomposer.org/download/2.10.3/composer.phar" "$COMPOSER_DOWNLOAD" \
    "7a2d379d5b8ffdaa028580ef26494c36d2feef4b178d3dd1473a4dbc5e17c8d6" \
    && "$PHP_BIN" "$COMPOSER_DOWNLOAD" --version >/dev/null 2>&1 \
    && chmod +x "$COMPOSER_DOWNLOAD" 2>/dev/null \
    && mv -f -- "$COMPOSER_DOWNLOAD" "$COMPOSER_BIN"; then
    COMPOSER_READY=1
    ok "Composer local preparado em ./composer."
else
    rm -f -- "$COMPOSER_DOWNLOAD"
    err "Não foi possível preparar o Composer local (download, integridade ou execução PHAR)."
    exit 1
fi

if [ "$COMPOSER_READY" -eq 1 ]; then
    log "Instalando dependências PHP (Composer)..."
    if ! "$PHP_BIN" "$COMPOSER_BIN" install --no-interaction --no-plugins --no-scripts; then
        err "composer install falhou; confira acima extensões, conectividade e permissões. Instalação interrompida."
        exit 1
    else
        "$PHP_BIN" "$COMPOSER_BIN" check-platform-reqs || exit 1
        "$PHP_BIN" -r 'require $argv[1];' "$CURRENT_DIR/vendor/autoload.php" || exit 1
        ok "Dependências PHP instaladas e autoload validado."
    fi
fi

INSTALLER_TOKEN=""
TOKEN_STORE_PATH="${FILEMANAGER_TOKENS_FILE:-$CURRENT_DIR/database/tokens.lotus}"
case "$TOKEN_STORE_PATH" in
    /*) ;;
    *) TOKEN_STORE_PATH="$CURRENT_DIR/$TOKEN_STORE_PATH" ;;
esac
if INSTALLER_TOKEN="$(generate_installer_token)" && [ -n "$INSTALLER_TOKEN" ]; then
    if [ "$IS_ROOT" -eq 1 ] && [ "$FILEMANAGER_USER" != "root" ]; then
        TOKEN_STORE_DIR="$(dirname -- "$TOKEN_STORE_PATH")"
        if ! run_priv chown "$FILEMANAGER_USER" "$TOKEN_STORE_DIR" "$TOKEN_STORE_PATH" "$TOKEN_STORE_PATH.lock" 2>/dev/null; then
            INSTALLER_TOKEN=""
        fi
    fi
else
    INSTALLER_TOKEN=""
fi

# ---------------------------------------------------------------------
# 11) Helper privilegiado e restrito para a rota freeRam
# ---------------------------------------------------------------------
DROP_CACHES_HELPER="/usr/local/sbin/filemanager-drop-caches"
FILEMANAGER_UID="$(id -u "$FILEMANAGER_USER" 2>/dev/null)"
[ -z "$FILEMANAGER_UID" ] && FILEMANAGER_UID="unknown"
DROP_CACHES_SUDOERS="/etc/sudoers.d/filemanager-drop-caches-$FILEMANAGER_UID"
FREE_RAM_OK=0

drop_caches_is_available() {
    [ -x "$DROP_CACHES_HELPER" ] || return 1
    [ -x /usr/bin/sudo ] || return 1

    if [ "$IS_ROOT" -eq 1 ]; then
        return 0
    fi

    /usr/bin/sudo -n -l "$DROP_CACHES_HELPER" >/dev/null 2>&1
}

configure_drop_caches() {
    local helper_tmp sudoers_tmp

    if [ ! -e /proc/sys/vm/drop_caches ]; then
        warn "freeRam indisponível: este sistema não oferece /proc/sys/vm/drop_caches."
        return 1
    fi

    if [ "$IS_ROOT" -ne 1 ] && [ -z "$SUDO" ]; then
        if drop_caches_is_available; then
            ok "Helper de freeRam já está configurado para $FILEMANAGER_USER."
            return 0
        fi

        warn "freeRam não funcionará: a instalação está sem root e sem sudo não interativo."
        return 1
    fi

    if [ ! -x /usr/bin/sudo ]; then
        pkg_install sudo >/dev/null 2>&1
    fi
    if [ ! -x /usr/bin/sudo ]; then
        warn "freeRam não funcionará: /usr/bin/sudo não está disponível."
        return 1
    fi

    helper_tmp="$(mktemp 2>/dev/null)"
    sudoers_tmp="$(mktemp 2>/dev/null)"
    if [ -z "$helper_tmp" ] || [ -z "$sudoers_tmp" ]; then
        [ -n "$helper_tmp" ] && rm -f -- "$helper_tmp"
        [ -n "$sudoers_tmp" ] && rm -f -- "$sudoers_tmp"
        warn "freeRam não funcionará: não foi possível criar arquivos temporários."
        return 1
    fi

    printf '%s\n' \
        '#!/bin/sh' \
        'set -eu' \
        '' \
        '/usr/bin/sync' \
        "printf '3\\n' > /proc/sys/vm/drop_caches" > "$helper_tmp"

    printf '%s ALL=(root) NOPASSWD: %s\n' \
        "$FILEMANAGER_USER" "$DROP_CACHES_HELPER" > "$sudoers_tmp"

    if ! command -v visudo >/dev/null 2>&1 \
        || ! visudo -cf "$sudoers_tmp" >/dev/null 2>&1; then
        rm -f -- "$helper_tmp" "$sudoers_tmp"
        warn "freeRam não funcionará: não foi possível validar a regra sudoers."
        return 1
    fi

    if ! run_priv install -o root -g root -m 0755 "$helper_tmp" "$DROP_CACHES_HELPER" \
        || ! run_priv install -o root -g root -m 0440 "$sudoers_tmp" "$DROP_CACHES_SUDOERS"; then
        rm -f -- "$helper_tmp" "$sudoers_tmp"
        warn "freeRam não funcionará: não foi possível instalar o helper privilegiado."
        return 1
    fi

    rm -f -- "$helper_tmp" "$sudoers_tmp"
    ok "freeRam configurado com permissão restrita para $FILEMANAGER_USER."
    return 0
}

configure_drop_caches && FREE_RAM_OK=1

# ---------------------------------------------------------------------
# 12) Inicialização automática no boot (com cascata de fallbacks)
# ---------------------------------------------------------------------
log "Configurando inicialização automática..."
CURRENT_DIR="$(pwd -P)"
RUNTIME_ADDRESS_FILE="$CURRENT_DIR/.runtime/server-address"
SERVER_ALREADY_RUNNING=0
if bash "$CURRENT_DIR/filemanagerctl" status >/dev/null 2>&1; then
    SERVER_ALREADY_RUNNING=1
else
    # Impede que o instalador reutilize o endereço deixado por uma execução
    # anterior enquanto aguarda o novo servidor publicar a porta efetiva.
    rm -f -- "$RUNTIME_ADDRESS_FILE" 2>/dev/null
fi

# Instalar o controlador antes de iniciar qualquer supervisor. Diferentemente
# de "killall php", ele para primeiro o systemd/screen responsável por recriar
# o processo. O script local é sempre mantido como forma de acesso garantida.
CONTROL_SCRIPT="$CURRENT_DIR/filemanagerctl"
CONTROL_COMMAND="bash $CONTROL_SCRIPT"
if [ -f "$CONTROL_SCRIPT" ]; then
    chmod +x "$CONTROL_SCRIPT" 2>/dev/null
    if run_priv ln -sfn "$CONTROL_SCRIPT" /usr/local/bin/filemanagerctl 2>/dev/null; then
        CONTROL_COMMAND="bash $CONTROL_SCRIPT"
        ok "Comando de controle instalado: filemanagerctl"
    elif ln -sfn "$CONTROL_SCRIPT" "$LOCAL_BIN/filemanagerctl" 2>/dev/null; then
        CONTROL_COMMAND="bash $CONTROL_SCRIPT"
        ok "Comando de controle instalado em $LOCAL_BIN/filemanagerctl"
    else
        warn "Não foi possível adicionar filemanagerctl ao PATH; use $CONTROL_SCRIPT."
    fi
else
    warn "Controlador filemanagerctl não encontrado no repositório."
fi

# O mesmo controlador migra cron antigo, serializa mudanças e inicia a
# supervisão. Instalações existentes podem atualizar somente estes scripts.
ensure_cmd flock util-linux
ensure_cmd setsid util-linux

# Quando o instalador roda como root para outra conta (SUDO_USER ou
# FILEMANAGER_SERVICE_USER), o clone, o pcg e o estado pertencem ao root.
# O serviço roda como FILEMANAGER_USER e o runtime-exec rejeita pcg sem
# leitura (0700 root); entregue a árvore ao usuário do serviço antes de iniciar.
if [ "$IS_ROOT" -eq 1 ] && [ "$FILEMANAGER_USER" != "root" ]; then
    FILEMANAGER_GROUP="$(id -g "$FILEMANAGER_USER" 2>/dev/null)"
    if run_priv chown -R "$FILEMANAGER_USER${FILEMANAGER_GROUP:+:$FILEMANAGER_GROUP}" "$CURRENT_DIR"; then
        log "Arquivos da instalação ajustados para $FILEMANAGER_USER."
    else
        warn "Não foi possível ajustar o proprietário de $CURRENT_DIR para $FILEMANAGER_USER."
    fi
fi

# shellcheck source=scripts/install-supervision.sh
# A full repair resumes a server stopped for maintenance. A supervision-only
# upgrade keeps its existing lifecycle policy, as does an explicit disable.
if ! source "$CURRENT_DIR/scripts/install-supervision.sh" --start-after-repair; then
    err "Falha ao configurar supervisão; consulte as mensagens acima antes de iniciar outra instância."
    exit 1
fi

# ---------------------------------------------------------------------
# 13) Exibir link de acesso
# ---------------------------------------------------------------------
IP_ADDR=""
if command -v hostname >/dev/null 2>&1; then
    IP_ADDR=$(hostname -I 2>/dev/null | awk '{print $1}')
fi
if [ -z "$IP_ADDR" ] && command -v ip >/dev/null 2>&1; then
    IP_ADDR=$(ip -4 addr show scope global 2>/dev/null | grep -oP '(?<=inet\s)\d+(\.\d+){3}' | head -n1)
fi
[ -z "$IP_ADDR" ] && IP_ADDR="localhost"

PORT=""
PROTOCOL="http"
RUNTIME_PID=""
RUNTIME_PORT=""
RUNTIME_PROTOCOL=""
RUNTIME_HOST=""
RUNTIME_WAIT=0
[ "$SERVER_ALREADY_RUNNING" -eq 0 ] && RUNTIME_WAIT=30

# O middleware pode trocar a porta configurada quando ela já estiver em uso.
# Nesse caso, ele publica aqui a mesma porta mostrada em sua saída de startup.
while :; do
    if [ -r "$RUNTIME_ADDRESS_FILE" ]; then
        read -r RUNTIME_PID RUNTIME_PORT RUNTIME_PROTOCOL RUNTIME_HOST < "$RUNTIME_ADDRESS_FILE"
        case "$RUNTIME_PID" in ''|*[!0-9]*) RUNTIME_PID="" ;; esac
        case "$RUNTIME_PORT" in ''|*[!0-9]*) RUNTIME_PORT="" ;; esac
        if [ -n "$RUNTIME_PID" ] && [ -n "$RUNTIME_PORT" ] \
            && [ "$RUNTIME_PORT" -ge 1 ] \
            && [ "$RUNTIME_PORT" -le 65535 ] \
            && [ -n "$RUNTIME_HOST" ] \
            && { [ "$RUNTIME_PROTOCOL" = "http" ] || [ "$RUNTIME_PROTOCOL" = "https" ]; } \
            && kill -0 "$RUNTIME_PID" 2>/dev/null; then
            PORT="$RUNTIME_PORT"
            PROTOCOL="$RUNTIME_PROTOCOL"
            IP_ADDR="$RUNTIME_HOST"
            break
        fi
    fi

    [ "$RUNTIME_WAIT" -le 0 ] && break
    sleep 1
    RUNTIME_WAIT=$((RUNTIME_WAIT - 1))
done

if [ -z "$PORT" ]; then
    if [ -f "plugins/configInterface.json" ]; then
        PORT=$(grep '"port":' plugins/configInterface.json | sed 's/[^0-9]*//g')
    fi
    [ -z "$PORT" ] && PORT="8080"

    SSL=""
    if [ -f "plugins/configInterface.json" ]; then
        SSL=$(grep '"ssl":' plugins/configInterface.json | cut -d: -f2 | sed 's/[", ]//g')
    fi
    if [ "$SSL" != "false" ] && [ -n "$SSL" ]; then
        PROTOCOL="https"
    fi
fi

ok "Instalação concluída!"
log "Acesse o sistema em: $PROTOCOL://$IP_ADDR:$PORT"
if [ -n "$INSTALLER_TOKEN" ]; then
    log "Token administrativo: $INSTALLER_TOKEN"
    log "Validade do token: 365 dias."
else
    warn "Não foi possível gerar o token administrativo; consulte as permissões e o armazenamento de tokens."
fi
if [ "$FREE_RAM_OK" -ne 1 ]; then
    warn "Instalação concluída sem freeRam; essa função exige root ou sudo não interativo durante a instalação."
fi
if [ -f "$CONTROL_SCRIPT" ]; then
    log "Para desligar agora: $CONTROL_COMMAND stop"
    log "Para desligar e desativar no boot: $CONTROL_COMMAND disable"
fi
