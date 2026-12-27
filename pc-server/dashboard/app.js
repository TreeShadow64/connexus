// Connexus PC Hub — dashboard client.

const POLL_INTERVAL_MS = 2000;
const DEVICES_POLL_INTERVAL_MS = 3000;

const DAY_NAMES = ["DOM", "LUN", "MAR", "MER", "GIO", "VEN", "SAB"];
const MONTH_NAMES = ["GEN", "FEB", "MAR", "APR", "MAG", "GIU", "LUG", "AGO", "SET", "OTT", "NOV", "DIC"];
const PC_ONLINE_THRESHOLD_MS = 3 * 60 * 1000;

let currentView = "overview";
let lastStatus = null;
let devicesPollHandle = null;

// ---------- orologio ----------

function tickClock() {
    const now = new Date();
    const h = String(now.getHours()).padStart(2, "0");
    const m = String(now.getMinutes()).padStart(2, "0");
    const s = String(now.getSeconds()).padStart(2, "0");
    document.getElementById("clockLabel").textContent = `${h}:${m}:${s}`;
    document.getElementById("dateLabel").textContent =
        `${DAY_NAMES[now.getDay()]} ${String(now.getDate()).padStart(2, "0")} ${MONTH_NAMES[now.getMonth()]}`;
}

// ---------- dialogo generico (sostituisce prompt/confirm/alert nativi:
// pywebview non li implementa in modo affidabile) ----------

function hudDialog(message, { isPrompt = false, defaultValue = "", okOnly = false } = {}) {
    return new Promise(resolve => {
        const backdrop = document.getElementById("hudDialogBackdrop");
        const input = document.getElementById("hudDialogInput");
        const cancelBtn = document.getElementById("hudDialogCancel");
        const okBtn = document.getElementById("hudDialogOk");

        document.getElementById("hudDialogMessage").textContent = message;
        input.hidden = !isPrompt;
        input.value = defaultValue;
        cancelBtn.hidden = okOnly;

        const close = value => {
            backdrop.hidden = true;
            cancelBtn.removeEventListener("click", onCancel);
            okBtn.removeEventListener("click", onOk);
            input.removeEventListener("keydown", onKeydown);
            resolve(value);
        };
        const onCancel = () => close(isPrompt ? null : false);
        const onOk = () => close(isPrompt ? input.value : true);
        const onKeydown = e => {
            if (e.key === "Enter") onOk();
            if (e.key === "Escape") onCancel();
        };

        cancelBtn.addEventListener("click", onCancel);
        okBtn.addEventListener("click", onOk);
        input.addEventListener("keydown", onKeydown);
        backdrop.hidden = false;
        if (isPrompt) { input.focus(); input.select(); }
    });
}

function hudPrompt(message, defaultValue = "") {
    return hudDialog(message, { isPrompt: true, defaultValue });
}

function hudConfirm(message) {
    return hudDialog(message);
}

function hudAlert(message) {
    return hudDialog(message, { okOnly: true });
}

// Scelta della TV trovata sulla rete (con inserimento manuale dell'IP come riserva)
function hudChooseTv(found) {
    return new Promise(resolve => {
        const backdrop = document.createElement("div");
        backdrop.className = "hud-dialog-backdrop";
        const box = document.createElement("div");
        box.className = "hud-dialog";
        backdrop.appendChild(box);

        const title = document.createElement("div");
        title.className = "hud-dialog-message";
        title.textContent = found.tvs.length
            ? "Scegli la TV da controllare"
            : "Nessuna TV LG trovata sulla rete. Accendila e riprova, oppure inserisci l'indirizzo IP.";
        box.appendChild(title);

        const close = value => { backdrop.remove(); resolve(value); };

        found.tvs.forEach(tv => {
            const btn = document.createElement("button");
            btn.className = "hud-button";
            btn.style.cssText = "display:block; width:100%; text-align:left; margin-bottom:8px;";
            const current = tv.ip === found.current_ip ? "  [IN USO]" : "";
            btn.textContent = `${tv.name} — ${tv.ip}${current}`;
            btn.addEventListener("click", () => close({ ip: tv.ip, uuid: tv.uuid, name: tv.name }));
            box.appendChild(btn);
        });

        const input = document.createElement("input");
        input.className = "hud-dialog-input";
        input.placeholder = "oppure IP a mano (es. 192.168.1.20)";
        input.style.marginTop = "6px";
        box.appendChild(input);

        const actions = document.createElement("div");
        actions.className = "hud-dialog-actions";
        const cancel = document.createElement("button");
        cancel.className = "hud-button";
        cancel.textContent = "ANNULLA";
        cancel.addEventListener("click", () => close(null));
        const useIp = document.createElement("button");
        useIp.className = "hud-button";
        useIp.textContent = "USA QUESTO IP";
        const submitManual = () => { if (input.value.trim()) close({ ip: input.value.trim(), uuid: "", name: "" }); };
        useIp.addEventListener("click", submitManual);
        input.addEventListener("keydown", e => {
            if (e.key === "Enter") submitManual();
            if (e.key === "Escape") close(null);
        });
        actions.append(cancel, useIp);
        box.appendChild(actions);

        document.body.appendChild(backdrop);
    });
}

// ---------- navigazione ----------

function switchView(name) {
    currentView = name;
    document.querySelectorAll(".view").forEach(el => {
        el.hidden = el.id !== `view-${name}`;
    });
    document.querySelectorAll(".app-nav-item").forEach(el => {
        el.classList.toggle("active", el.dataset.view === name);
    });
    if (name === "trova") {
        loadDevices();
        if (!devicesPollHandle) devicesPollHandle = setInterval(loadDevices, DEVICES_POLL_INTERVAL_MS);
    } else if (devicesPollHandle) {
        clearInterval(devicesPollHandle);
        devicesPollHandle = null;
    }
    if (name === "rete") showReteSubview(currentReteSubview);
    if (name === "tv") showTvSubview(currentTvSubview);
}

document.querySelectorAll(".app-nav-item").forEach(el => {
    el.addEventListener("click", () => switchView(el.dataset.view));
});

document.getElementById("gearButton").addEventListener("click", () => switchView("sistema"));

// ---------- azioni (pulsanti che comandano il backend) ----------

async function runAction(action, payload = {}) {
    try {
        const res = await fetch("/action", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ action, payload }),
        });
        return await res.json();
    } catch (e) {
        return { ok: false, error: String(e) };
    }
}

// ---------- card generiche ----------

function statCard(eyebrow, label, value, dotState, actionsHtml = "") {
    return `
        <div class="hud-panel">
            <div class="hud-panel-header">
                <span class="hud-eyebrow">${eyebrow}</span>
                <span class="hud-dot ${dotState}"></span>
            </div>
            <div class="hud-title" style="font-size:13px; margin-bottom:6px;">${label}</div>
            <div class="hud-value hud-mono" style="font-size:13px; margin-bottom:${actionsHtml ? "10px" : "0"};">${value}</div>
            ${actionsHtml}
        </div>
    `;
}

// ---------- overview ----------

function renderStatCards(status) {
    const cards = [
        statCard("condivisione schermo", "Schermo PC",
            status.screen_viewers > 0 ? `${status.screen_viewers} spettatori` : "0 spettatori",
            status.screen_viewers > 0 ? "on" : "off"),
        statCard("specchio dal telefono", "Projector",
            status.projector_active ? "in ricezione" : "fermo",
            status.projector_active ? "on" : "off"),
        statCard("webcam verso pc", "Virtual Camera",
            status.virtualcam_error ? "errore" : (status.virtualcam_active ? "attiva" : "non attiva"),
            status.virtualcam_error ? "warn" : (status.virtualcam_active ? "on" : "off")),
        statCard("webcam verso telefono", "Camera UVC",
            status.uvccam_active ? `attiva (cam ${status.uvccam_device})` : "non attiva",
            status.uvccam_active ? "on" : "off"),
        statCard("ftp / cartelle", "Condivisioni file",
            `${status.shares.length} attive`,
            status.shares.length > 0 ? "on" : "off"),
        statCard("sblocco uac da remoto", "Servizio elevato",
            status.service_installed ? "installato" : "non installato",
            status.service_installed ? "on" : "warn"),
    ];
    document.getElementById("statCards").innerHTML = cards.join("");
}

function renderTopbar(status) {
    document.getElementById("hostnameLabel").textContent = `HOST // ${status.hostname.toUpperCase()}`;
    document.getElementById("clientsLabel").textContent = `${status.connected_clients} DISPOSITIVI CONNESSI`;
    const accountEl = document.getElementById("accountStatus");
    if (status.account_paired) {
        accountEl.textContent = "abbinato";
        accountEl.style.color = "var(--green)";
    } else {
        accountEl.textContent = "non abbinato";
        accountEl.style.color = "var(--amber)";
    }
}

// ---------- schermo & proiezione ----------

// ---------- webcam ----------


// ---------- TV ----------

let currentTvSubview = "telecomando";
let tvLocalPath = "";
let tvRenderers = [];

document.querySelectorAll("#view-tv .hud-subnav-item").forEach(el => {
    el.addEventListener("click", () => showTvSubview(el.dataset.subview));
});

function showTvSubview(name) {
    currentTvSubview = name;
    document.querySelectorAll("#view-tv .hud-subnav-item").forEach(el => {
        el.classList.toggle("active", el.dataset.subview === name);
    });
    document.getElementById("subview-telecomando").hidden = name !== "telecomando";
    document.getElementById("subview-condividi").hidden = name !== "condividi";
    document.getElementById("subview-schermo").hidden = name !== "schermo";
    if (name === "schermo" && lastStatus) updateTvScreenUI(lastStatus);
    if (name === "condividi") {
        if (document.getElementById("tvLocalEntries").children.length === 0) tvLoadLocal();
        if (lastStatus) updateTvShareUI(lastStatus);
    }
}

// ---------- mouse sulla TV (puntatore del Magic Remote) ----------

document.addEventListener("DOMContentLoaded", () => {
    const pad = document.getElementById("tvTouchpad");
    if (!pad) return;
    let last = null, ax = 0, ay = 0, timer = null, busy = false;
    const flush = async () => {
        timer = null;
        const dx = Math.round(ax), dy = Math.round(ay);
        if (!dx && !dy) return;
        if (busy) { timer = setTimeout(flush, 20); return; }
        ax -= dx; ay -= dy;
        busy = true;
        await runAction("tv_pointer", { kind: "move", dx, dy });
        busy = false;
    };
    pad.addEventListener("mousemove", e => {
        if (last) { ax += (e.clientX - last.x) * 2.2; ay += (e.clientY - last.y) * 2.2; }
        last = { x: e.clientX, y: e.clientY };
        if (!timer) timer = setTimeout(flush, 33);
    });
    pad.addEventListener("mouseleave", () => { last = null; });
    pad.addEventListener("click", () => runAction("tv_pointer", { kind: "click" }));
    pad.addEventListener("wheel", e => {
        e.preventDefault();
        runAction("tv_pointer", { kind: "scroll", dy: Math.round(-e.deltaY / 4) });
    }, { passive: false });
});

// ---------- secondo schermo sulla TV ----------

function updateTvScreenUI(status) {
    updateMouseUI(status.mouse_mode || "free");
    updateAudioRouteUI(status.tv_audio_route || "tv");
    updateTvModeUI(status.tv_mode || "mse");
    const on = !!status.tvscreen_active;
    document.getElementById("tvScreenState").textContent = on
        ? `acceso · ${status.tvscreen_viewers > 0 ? "la TV lo sta guardando" : "in attesa della TV"}`
        : "spento";
    document.getElementById("tvScreenOpenBtn").textContent = on ? "RIAPRI SULLA TV" : "MOSTRA SULLA TV";
    document.getElementById("tvScreenStopBtn").hidden = !on;
}

const MOUSE_BUTTONS = { free: "mouseModeFree", primary: "mouseModePrimary", secondary: "mouseModeSecondary" };

function updateMouseUI(mode) {
    Object.keys(MOUSE_BUTTONS).forEach(m => {
        const el = document.getElementById(MOUSE_BUTTONS[m]);
        if (!el) return;
        el.classList.toggle("active", m === mode);
        el.style.borderColor = m === mode ? "var(--cyan-glow)" : "";
        el.style.boxShadow = m === mode ? "0 0 10px rgba(111,227,255,.45)" : "";
    });
}

async function setMouseMode(mode) {
    const status = document.getElementById("tvScreenStatus");
    const result = await runAction("mouse_confine", { mode });
    status.textContent = result.message || result.error || "Errore";
    updateMouseUI(result.mode || mode);
}

const TV_MODE_BUTTONS = { mse: "tvModeMse", rtc: "tvModeRtc" };

function updateTvModeUI(mode) {
    Object.keys(TV_MODE_BUTTONS).forEach(m => {
        const el = document.getElementById(TV_MODE_BUTTONS[m]);
        if (!el) return;
        el.classList.toggle("active", m === mode);
        el.style.borderColor = m === mode ? "var(--cyan-glow)" : "";
        el.style.boxShadow = m === mode ? "0 0 10px rgba(111,227,255,.45)" : "";
    });
}

async function setTvMode(mode) {
    const status = document.getElementById("tvScreenStatus");
    const result = await runAction("tv_mode", { mode });
    status.textContent = result.message || result.error || "Errore";
    updateTvModeUI(result.mode || mode);
}

const AUDIO_BUTTONS = { tv: "audioRouteTv", pc: "audioRoutePc" };

function updateAudioRouteUI(route) {
    Object.keys(AUDIO_BUTTONS).forEach(r => {
        const el = document.getElementById(AUDIO_BUTTONS[r]);
        if (!el) return;
        el.classList.toggle("active", r === route);
        el.style.borderColor = r === route ? "var(--cyan-glow)" : "";
        el.style.boxShadow = r === route ? "0 0 10px rgba(111,227,255,.45)" : "";
    });
}

async function setAudioRoute(route) {
    const status = document.getElementById("tvScreenStatus");
    const result = await runAction("tv_audio_route", { route });
    status.textContent = result.message || result.error || "Errore";
    updateAudioRouteUI(result.route || route);
}

async function tvScreenOpen(reset = false) {
    const status = document.getElementById("tvScreenStatus");
    status.textContent = reset ? "Ripristino il browser della TV e riapro il secondo schermo..." : "Creo il monitor virtuale e lo apro sulla TV...";
    const result = await runAction("tvscreen_open", reset ? { reset: true } : {});
    status.textContent = result.type === "tv_ok"
        ? "Fatto. Sposta il mouse oltre il bordo destro dello schermo per usarlo."
        : (result.message || result.error || "Operazione non riuscita");
    loadStatus();
}

async function tvScreenStop() {
    const status = document.getElementById("tvScreenStatus");
    const result = await runAction("tvscreen_stop");
    status.textContent = result.ok ? "Secondo schermo spento: le finestre tornano sullo schermo principale." : (result.error || "Errore");
    loadStatus();
}

function tvSetStatus(text) {
    document.getElementById("tvStatus").textContent = text;
}

async function tvPair() {
    tvSetStatus("Ricerca delle TV sulla rete...");
    const found = await runAction("tv_discover");
    if (found.type !== "tv_found") {
        tvSetStatus(found.message || found.error || "Ricerca delle TV non riuscita");
        return;
    }
    const tv = await hudChooseTv(found);
    if (!tv) { tvSetStatus(""); return; }

    const chosen = await runAction("tv_set", tv);
    if (chosen.type !== "tv_ok") { tvSetStatus(chosen.message || "Errore"); return; }
    if (chosen.paired) {
        tvSetStatus(`${tv.name || tv.ip}: gia' abbinata, pronta all'uso`);
        document.getElementById("tvPairStatus").textContent = `TV abbinata: ${tv.name || tv.ip}`;
        return;
    }

    tvSetStatus("Abbinamento in corso... accetta il prompt sullo schermo della TV");
    const result = await runAction("tv_pair");
    tvSetStatus(result.message || (result.ok === false ? "Errore" : ""));
    const ok = result.type === "tv_ok";
    if (ok && lastStatus) { lastStatus.tv_paired = true; }
    document.getElementById("tvPairStatus").textContent =
        ok ? `TV abbinata: ${tv.name || tv.ip}` : "Abbinamento non riuscito";
}

async function tvCommand(action) {
    const result = await runAction("tv_command", { action });
    tvSetStatus(result.message || "");
}

async function tvDpad(direction) {
    const result = await runAction("tv_dpad", { direction });
    tvSetStatus(result.message || "");
}

async function tvButton(name) {
    const result = await runAction("tv_button", { name });
    tvSetStatus(result.message || "");
}

async function tvRefreshApps() {
    tvSetStatus("Ricerca app installate...");
    const result = await runAction("tv_list_apps");
    if (result.type !== "tv_apps") { tvSetStatus(result.message || "Errore nel leggere le app"); return; }
    const grid = document.getElementById("tvAppGrid");
    grid.innerHTML = result.apps.map(app => `
        <div class="tv-app-tile" onclick='tvLaunchApp(${JSON.stringify(app.id)})' title="${app.title}">
            ${app.icon ? `<img src="${app.icon}" />` : `<div style="width:40px;height:40px;background:var(--bg-panel);"></div>`}
            <span>${app.title}</span>
        </div>
    `).join("");
    tvSetStatus(`Trovate ${result.apps.length} app.`);
}

async function tvLaunchApp(appId) {
    const result = await runAction("tv_launch_app", { app_id: appId });
    tvSetStatus(result.message || "");
}

async function tvRefreshInputs() {
    tvSetStatus("Ricerca sorgenti...");
    const result = await runAction("tv_list_inputs");
    if (result.type !== "tv_inputs") { tvSetStatus(result.message || "Errore nel leggere le sorgenti"); return; }
    const container = document.getElementById("tvInputList");
    if (result.inputs.length === 0) {
        container.innerHTML = `<div class="hud-mono" style="font-size:11px; color:var(--text-faint);">nessuna sorgente trovata</div>`;
        return;
    }
    container.innerHTML = result.inputs.map(inp => `
        <div class="tv-input-row" onclick='tvSwitchInput(${JSON.stringify(inp.id)})'>${inp.label}</div>
    `).join("");
}

async function tvSwitchInput(inputId) {
    const result = await runAction("tv_switch_input", { input_id: inputId });
    tvSetStatus(result.message || "");
}

// ---------- TV: condividi con la TV (DLNA) ----------

async function tvCastDiscover() {
    tvSetStatus2("Ricerca TV in corso...");
    const result = await runAction("cast_discover");
    tvRenderers = result.renderers || [];
    const select = document.getElementById("tvRendererSelect");
    select.innerHTML = tvRenderers.length
        ? tvRenderers.map((name, i) => `<option value="${i}">${name}</option>`).join("")
        : `<option value="">— nessuna TV trovata —</option>`;
    tvSetStatus2(`Trovate ${tvRenderers.length} TV.`);
}

function tvSetStatus2(text) {
    document.getElementById("tvCastStatus").textContent = text;
}

function updateTvShareUI(status) {
    const statusEl = document.getElementById("tvShareStatus");
    const button = document.getElementById("tvShareButton");
    if (!statusEl || !button) return;
    if (status.tv_share_active) {
        statusEl.textContent = `condivisa: ${status.tv_share_folder}`;
        statusEl.title = status.tv_share_folder;
        statusEl.classList.add("connected");
        button.textContent = "FERMA CONDIVISIONE";
    } else {
        statusEl.textContent = "non condivisa";
        statusEl.classList.remove("connected");
        button.textContent = "CONDIVIDI QUESTA CARTELLA";
    }
}

async function toggleTvShare() {
    if (lastStatus && lastStatus.tv_share_active) {
        const result = await runAction("stop_tv_share");
        tvSetStatus2(result.ok ? "Condivisione con la TV fermata." : `Errore: ${result.error}`);
        return;
    }
    if (!tvLocalPath) {
        tvSetStatus2("Naviga prima dentro una cartella da condividere (non si può condividere l'elenco unità).");
        return;
    }
    tvSetStatus2(`Condivisione di ${tvLocalPath} con la TV...`);
    const result = await runAction("start_tv_share", { folder: tvLocalPath });
    tvSetStatus2(result.ok ? "Condivisione avviata: apri Smart Share sulla TV per sfogliarla." : `Errore: ${result.error}`);
}

// ---------- ultime cartelle ricordate (si salvano sul PC) ----------
const lastSavedPaths = { tv_folder: null, ftp_folder: null };

function rememberPath(key, value) {
    if (lastSavedPaths[key] === value) return;
    lastSavedPaths[key] = value;
    runAction("paths_set", { key, value });
}

// ripristino all'avvio: prima che l'utente apra le schede
runAction("paths_get").then(r => {
    if (!r || !r.ok) return;
    if (r.tv_folder && !tvLocalPath) tvLocalPath = r.tv_folder;
    if (r.ftp_folder && !fzLocalPath) fzLocalPath = r.ftp_folder;
    lastSavedPaths.tv_folder = r.tv_folder || "";
    lastSavedPaths.ftp_folder = r.ftp_folder || "";
});

async function tvLoadLocal() {
    rememberPath("tv_folder", tvLocalPath);
    document.getElementById("tvLocalPath").textContent = tvLocalPath || "unità disco";
    document.getElementById("tvLocalEntries").innerHTML = `<div class="hud-mono" style="font-size:12px; color:var(--text-dim);">caricamento...</div>`;
    try {
        const res = await fetch(`/local/list?path=${encodeURIComponent(tvLocalPath)}`);
        const result = await res.json();
        if (!result.ok) throw new Error(result.error || "errore sconosciuto");
        renderTvEntries(result.entries, tvLocalPath !== "");
        tvLoadTree(result.entries);
    } catch (e) {
        document.getElementById("tvLocalEntries").innerHTML = `<div class="hud-mono" style="font-size:12px; color:var(--red);">Errore: ${e.message}</div>`;
    }
}

function renderTvEntries(entries, canGoUp) {
    const container = document.getElementById("tvLocalEntries");
    const rows = [];
    if (canGoUp) rows.push(`<div class="ftp-entry" onclick="tvLocalUp()"><span class="ftp-entry-name">.. (su)</span></div>`);
    if (entries.length === 0) rows.push(`<div class="hud-mono" style="font-size:12px; color:var(--text-faint); padding:8px 4px;">cartella vuota</div>`);
    let fileCount = 0, dirCount = 0, totalSize = 0;
    for (const entry of entries) {
        if (entry.is_dir) dirCount++; else { fileCount++; totalSize += entry.size; }
        const icon = entry.is_dir ? "▤" : "▢";
        const sizeText = entry.is_dir ? "" : formatBytes(entry.size);
        const nav = entry.is_dir ? `onclick='tvLocalOpen(${JSON.stringify(entry.name)})'` : "";
        const arrow = !entry.is_dir
            ? `<span class="ftp-entry-arrow" title="casta su TV" onclick='tvCastFile(${JSON.stringify(entry.name)}); event.stopPropagation();'>📺</span>`
            : "";
        rows.push(`
            <div class="ftp-entry" ${nav}>
                <span class="ftp-entry-name">${icon} ${entry.name}</span>
                <span class="ftp-entry-size">${sizeText}</span>
                <span class="ftp-entry-date">${entry.modified || ""}</span>
                ${arrow}
            </div>
        `);
    }
    container.innerHTML = rows.join("");
    document.getElementById("tvLocalFooter").textContent =
        `${fileCount} file e ${dirCount} cartelle — ${formatBytes(totalSize)} totali`;
}

function tvLoadTree(childEntries) {
    const container = document.getElementById("tvLocalTree");
    const parent = fzLocalParentPath(tvLocalPath);
    if (parent === null) {
        renderFzTreeFlat(container, childEntries, "tvLocalOpen");
        return;
    }
    fetch(`/local/list?path=${encodeURIComponent(parent)}`)
        .then(res => res.json())
        .then(result => {
            if (!result.ok) throw new Error(result.error);
            renderFzTreeNested(container, result.entries, fzLocalCurrentName(tvLocalPath), childEntries, "tvLocalTreeGo", "tvLocalOpen");
        })
        .catch(() => { container.innerHTML = `<div class="fz-tree-node" style="color:var(--red); cursor:default;">errore</div>`; });
}

function tvLocalOpen(name) {
    if (!tvLocalPath) tvLocalPath = name;
    else if (tvLocalPath.endsWith("\\")) tvLocalPath += name;
    else tvLocalPath += "\\" + name;
    tvLoadLocal();
}

function tvLocalUp() {
    tvLocalPath = fzLocalParentPath(tvLocalPath) || "";
    tvLoadLocal();
}

function tvLocalTreeGo(name) {
    const parent = fzLocalParentPath(tvLocalPath);
    if (parent === null) tvLocalPath = name;
    else if (parent === "" || parent.endsWith("\\")) tvLocalPath = parent + name;
    else tvLocalPath = parent + "\\" + name;
    tvLoadLocal();
}

async function tvCastFile(filename) {
    const select = document.getElementById("tvRendererSelect");
    if (!select.value) { tvSetStatus2("Cerca e scegli prima una TV."); return; }
    const localPath = tvLocalPath.endsWith("\\") ? tvLocalPath + filename : `${tvLocalPath}\\${filename}`;
    tvSetStatus2(`Invio di ${filename} alla TV...`);
    const result = await runAction("cast_local_file", { local_path: localPath, renderer_index: parseInt(select.value, 10) });
    tvSetStatus2(result.message || "");
}

// ---------- file & rete ----------

let currentReteSubview = "attivita";
let fzLocalPath = "";
let fzRemoteShare = null; // { ip, port, password, name }
let fzRemotePath = "";
let fzPasswordCache = {};

document.querySelectorAll("#view-rete .hud-subnav-item").forEach(el => {
    el.addEventListener("click", () => showReteSubview(el.dataset.subview));
});

function showReteSubview(name) {
    currentReteSubview = name;
    document.querySelectorAll("#view-rete .hud-subnav-item").forEach(el => {
        el.classList.toggle("active", el.dataset.subview === name);
    });
    document.getElementById("subview-attivita").hidden = name !== "attivita";
    document.getElementById("subview-filezilla").hidden = name !== "filezilla";
    document.getElementById("subview-privata").hidden = name !== "privata";
    if (name === "attivita") loadTransferLog();
    if (name === "filezilla") {
        fzRefreshShares();
        if (lastStatus) updatePcShareUI(lastStatus);
        if (document.getElementById("fzLocalEntries").children.length === 0) fzLoadLocal();
    }
    if (name === "privata") { privateRefreshStatus(); privateLoadGrid(); }
}

let privateGridFolder = "";
const PRIVATE_IMAGE = /\.(jpe?g|png|gif|webp|bmp)$/i;
const PRIVATE_VIDEO = /\.(mp4|mov|mkv|webm|avi|3gp|m4v)$/i;

function privateThumbUrl(path, size) {
    return `/private/thumb?path=${encodeURIComponent(path)}&size=${size}`;
}

function privateTile(label, icon, imagePath, onClick) {
    const tile = document.createElement("button");
    tile.className = "private-tile";
    tile.title = label;
    const picture = document.createElement("div");
    picture.className = "private-picture";
    picture.textContent = icon;
    if (imagePath !== null) {
        const img = document.createElement("img");
        img.loading = "lazy";
        img.alt = "";
        img.onerror = () => img.remove();
        img.src = privateThumbUrl(imagePath, 256);
        picture.appendChild(img);
    }
    const name = document.createElement("div");
    name.className = "private-name";
    name.textContent = label;
    tile.append(picture, name);
    tile.addEventListener("click", onClick);
    return tile;
}

function privatePreview(path) {
    const veil = document.createElement("div");
    veil.className = "private-veil";
    const img = document.createElement("img");
    img.alt = "";
    img.src = privateThumbUrl(path, 1024);
    veil.appendChild(img);
    veil.addEventListener("click", () => veil.remove());
    document.body.appendChild(veil);
}

async function privateLoadGrid() {
    const grid = document.getElementById("privateGrid");
    const folder = privateGridFolder;
    let entries = [];
    try {
        const result = await (await fetch(`/private/list?path=${encodeURIComponent(folder)}`)).json();
        if (result.ok) entries = result.entries;
    } catch (e) { /* nessuna cartella scelta: griglia vuota */ }
    if (folder !== privateGridFolder) return;     // nel frattempo si e' cambiata cartella
    document.getElementById("privateGridPath").textContent = folder ? "/" + folder : "";
    const tiles = [];
    if (folder) tiles.push(privateTile(".. (su)", "↰", null, () => {
        privateGridFolder = folder.split("/").slice(0, -1).join("/");
        privateLoadGrid();
    }));
    for (const entry of entries) {
        const path = folder ? `${folder}/${entry.name}` : entry.name;
        const media = !entry.dir && (PRIVATE_IMAGE.test(entry.name) || PRIVATE_VIDEO.test(entry.name));
        tiles.push(privateTile(entry.name, entry.dir ? "▤" : "▢", media || entry.dir ? path : null, () => {
            if (entry.dir) { privateGridFolder = path; privateLoadGrid(); }
            else if (media) privatePreview(path);
        }));
    }
    grid.replaceChildren(...tiles);
}

let privatePairTimer = null;
let privatePairPoll = null;
async function privateRefreshStatus() {
    const s = await runAction("private_status");
    if (!s.ok) return;
    document.getElementById("privateFolderLabel").textContent = s.folder || "nessuna";
    document.getElementById("privatePhoneLabel").textContent = s.paired ? `Telefono abbinato: ${s.phone_name || "Telefono"}` : "Telefono non abbinato";
    return s;
}
async function privateClearFolder() {
    if (!await hudConfirm("Togliere la cartella privata?")) return;
    const r = await runAction("private_clear_folder");
    document.getElementById("privateStatusMessage").textContent = r.error || "";
    privateRefreshStatus();
    privateGridFolder = ""; privateLoadGrid();
}
async function privateUnpairPhone() {
    if (!await hudConfirm("Scollegare il telefono abbinato?")) return;
    const r = await runAction("private_unpair");
    document.getElementById("privateStatusMessage").textContent = r.error || "";
    privateRefreshStatus();
}
async function privatePairPhone() {
    const before = await runAction("private_status");
    const r = await runAction("private_pair_qr");
    if (!r.ok) { await hudAlert(r.error || "Codice QR non disponibile"); return; }
    const backdrop = document.createElement("div"); backdrop.className = "hud-dialog-backdrop";
    const box = document.createElement("div"); box.className = "hud-dialog"; box.style.width = "min(380px, 90vw)";
    const title = document.createElement("div"); title.className = "hud-dialog-message"; title.textContent = "Inquadra il codice con il telefono";
    const qr = document.createElement("div"); qr.style.cssText = "background:#fff;padding:6px;margin:6px auto 12px;width:max-content;max-width:100%;"; qr.innerHTML = r.svg;
    const svg = qr.querySelector("svg"); if (svg) { svg.style.display = "block"; svg.style.width = "320px"; svg.style.height = "320px"; }
    const note = document.createElement("div"); note.className = "hud-mono"; note.textContent = "La finestra si chiude tra 120 secondi o quando il telefono si abbina.";
    const actions = document.createElement("div"); actions.className = "hud-dialog-actions";
    const close = document.createElement("button"); close.className = "hud-button"; close.textContent = "CHIUDI";
    const dismiss = () => { clearTimeout(privatePairTimer); clearInterval(privatePairPoll); backdrop.remove(); };
    close.addEventListener("click", dismiss); actions.appendChild(close); box.append(title, qr, note, actions); backdrop.appendChild(box); document.body.appendChild(backdrop);
    privatePairTimer = setTimeout(dismiss, 120000);
    privatePairPoll = setInterval(async () => { const s = await privateRefreshStatus(); if (s && s.pair_generation > (before.pair_generation || 0)) dismiss(); }, 1000);
}
function privateChooseFolder() {
    let path = "";
    const backdrop = document.createElement("div"); backdrop.className = "hud-dialog-backdrop";
    const box = document.createElement("div"); box.className = "hud-dialog"; box.style.width = "min(700px, 94vw)";
    const title = document.createElement("div"); title.className = "hud-dialog-message";
    const listing = document.createElement("div"); listing.style.cssText = "max-height:50vh;overflow:auto;margin:12px 0;";
    const actions = document.createElement("div"); actions.className = "hud-dialog-actions";
    const up = document.createElement("button"); up.className = "hud-button"; up.textContent = "SU";
    const cancel = document.createElement("button"); cancel.className = "hud-button"; cancel.textContent = "ANNULLA";
    const use = document.createElement("button"); use.className = "hud-button"; use.textContent = "USA QUESTA CARTELLA";
    const close = () => backdrop.remove(); cancel.onclick = close;
    const parentPath = value => { if (!value || /^[A-Za-z]:[\\/]*$/.test(value)) return ""; const p = value.replace(/[\\/]+$/, ""); const i = Math.max(p.lastIndexOf("\\"), p.lastIndexOf("/")); return i <= 1 && /^[A-Za-z]:/.test(p) ? p.slice(0, 3) : (i < 0 ? "" : p.slice(0, i + 1)); };
    async function load() {
        title.textContent = path || "Unità disco"; listing.replaceChildren();
        const res = await fetch(`/local/list?path=${encodeURIComponent(path)}`); const data = await res.json();
        if (!data.ok) { const msg = document.createElement("div"); msg.textContent = data.error || "Errore"; listing.appendChild(msg); return; }
        for (const entry of data.entries) {
            if (!entry.is_dir) continue;
            const button = document.createElement("button"); button.className = "hud-button"; button.style.cssText = "display:block;width:100%;text-align:left;margin:3px 0;";
            button.textContent = entry.name; button.addEventListener("click", () => { path = path ? path.replace(/[\\/]+$/, "") + "\\" + entry.name : entry.name; load(); }); listing.appendChild(button);
        }
    }
    up.onclick = () => { path = parentPath(path); load(); };
    use.onclick = async () => { const result = await runAction("private_set_folder", { folder: path }); if (!result.ok) { await hudAlert(result.error || "Cartella non valida"); return; } close(); privateRefreshStatus(); privateGridFolder = ""; privateLoadGrid(); };
    actions.append(up, cancel, use); box.append(title, listing, actions); backdrop.appendChild(box); document.body.appendChild(backdrop); load();
}

function formatBytes(bytes) {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

// ---------- attività trasferimenti ----------

async function loadTransferLog() {
    const container = document.getElementById("transferLog");
    try {
        const res = await fetch("/ftp/activity");
        const result = await res.json();
        const entries = result.entries || [];
        if (entries.length === 0) {
            container.innerHTML = `<div class="hud-panel hud-mono" style="color:var(--text-dim); font-size:12px;">nessun trasferimento ancora</div>`;
            return;
        }
        container.innerHTML = entries.map(e => `
            <div class="hud-row">
                <div class="hud-row-main">
                    <div class="hud-row-name" style="cursor:default;">${e.direction === "upload" ? "↑" : "↓"} ${e.filename}</div>
                    <div class="hud-row-detail">${e.direction === "upload" ? "verso" : "da"} ${e.share} — ${new Date(e.timestamp * 1000).toLocaleTimeString("it-IT")}${e.ok ? "" : " — errore: " + e.error}</div>
                </div>
                <span class="hud-dot ${e.ok ? "on" : "off"}"></span>
            </div>
        `).join("");
    } catch (e) {
        container.innerHTML = `<div class="hud-panel hud-mono" style="color:var(--red); font-size:12px;">Errore: ${e.message}</div>`;
    }
}

// ---------- Trasferimento File: pannello dual-pane ----------

let fzLogLines = [];

function fzLogAdd(text, isError) {
    const time = new Date().toLocaleTimeString("it-IT");
    fzLogLines.push({ text: `${time}  ${text}`, isError: !!isError });
    if (fzLogLines.length > 60) fzLogLines.shift();
    const el = document.getElementById("fzLog");
    el.innerHTML = fzLogLines.map(l => `<div class="fz-log-line ${l.isError ? "err" : ""}">${l.text}</div>`).join("");
    el.scrollTop = el.scrollHeight;
}

function updatePcShareUI(status) {
    const statusEl = document.getElementById("pcShareStatus");
    const button = document.getElementById("pcShareButton");
    if (!statusEl || !button) return;
    if (status.pc_share_active) {
        statusEl.textContent = `condivisa: ${status.pc_share_folder}`;
        statusEl.title = status.pc_share_folder;
        statusEl.classList.add("connected");
        button.textContent = "FERMA CONDIVISIONE";
    } else {
        statusEl.textContent = "non condivisa";
        statusEl.classList.remove("connected");
        button.textContent = "CONDIVIDI QUESTA CARTELLA";
    }
}

async function togglePcShare() {
    if (lastStatus && lastStatus.pc_share_active) {
        const result = await runAction("stop_pc_share");
        setFzStatus(result.ok ? "Condivisione fermata." : `Errore: ${result.error}`);
        return;
    }
    if (!fzLocalPath) {
        setFzStatus("Naviga prima dentro una cartella da condividere (non si può condividere l'elenco unità).");
        return;
    }
    const password = await hudPrompt("Password per questa condivisione (lascia vuoto per accesso libero):", "");
    if (password === null) return;
    setFzStatus(`Condivisione di ${fzLocalPath}...`);
    const result = await runAction("start_pc_share", { folder: fzLocalPath, password, read_only: false });
    setFzStatus(result.ok ? "Condivisione avviata." : `Errore: ${result.error}`);
}

function fzRefreshShares() {
    const status = lastStatus || { shares: [] };
    const select = document.getElementById("fzShareSelect");
    const currentValue = select.value;
    select.innerHTML = ['<option value="">— scegli una condivisione —</option>']
        .concat(status.shares.map((s, i) => `<option value="${i}">${s.name || "dispositivo"} (${s.ip}:${s.ftp_port})</option>`))
        .join("");
    select.dataset.shares = JSON.stringify(status.shares);
    if ([...select.options].some(o => o.value === currentValue)) select.value = currentValue;
}

async function fzOnShareSelected() {
    const select = document.getElementById("fzShareSelect");
    const shares = JSON.parse(select.dataset.shares || "[]");
    const share = shares[parseInt(select.value, 10)];
    const statusEl = document.getElementById("fzConnStatus");
    if (!share) {
        fzRemoteShare = null;
        document.getElementById("fzRemotePath").textContent = "non connesso";
        document.getElementById("fzRemoteEntries").innerHTML = "";
        document.getElementById("fzRemoteFooter").textContent = "non connesso";
        statusEl.textContent = "non connesso";
        statusEl.classList.remove("connected");
        return;
    }
    const cacheKey = `${share.ip}:${share.ftp_port}`;
    let password = fzPasswordCache[cacheKey];
    if (password === undefined) {
        password = await hudPrompt(`Password FTP per "${share.name || "dispositivo"}":`);
        if (password === null) { select.value = ""; return; }
        fzPasswordCache[cacheKey] = password;
    }
    fzRemoteShare = { ip: share.ip, port: share.ftp_port, password, name: share.name || "dispositivo" };
    fzRemotePath = "";
    statusEl.textContent = `connesso a ${fzRemoteShare.name}`;
    statusEl.classList.add("connected");
    fzLogAdd(`Connessione a ${fzRemoteShare.ip}:${fzRemoteShare.port}...`);
    fzLoadRemote();
}

async function fzLoadLocal() {
    rememberPath("ftp_folder", fzLocalPath);
    document.getElementById("fzLocalPath").textContent = fzLocalPath || "unità disco";
    document.getElementById("fzLocalEntries").innerHTML = `<div class="hud-mono" style="font-size:12px; color:var(--text-dim);">caricamento...</div>`;
    try {
        const res = await fetch(`/local/list?path=${encodeURIComponent(fzLocalPath)}`);
        const result = await res.json();
        if (!result.ok) throw new Error(result.error || "errore sconosciuto");
        renderFzEntries("fzLocalEntries", "fzLocalFooter", result.entries, true, fzLocalPath !== "");
        fzLoadLocalTree(result.entries);
    } catch (e) {
        document.getElementById("fzLocalEntries").innerHTML = `<div class="hud-mono" style="font-size:12px; color:var(--red);">Errore: ${e.message}</div>`;
    }
}

async function fzLoadRemote() {
    if (!fzRemoteShare) return;
    document.getElementById("fzRemotePath").textContent = "/" + fzRemotePath;
    document.getElementById("fzRemoteEntries").innerHTML = `<div class="hud-mono" style="font-size:12px; color:var(--text-dim);">caricamento...</div>`;
    try {
        const p = new URLSearchParams({ ip: fzRemoteShare.ip, port: fzRemoteShare.port, password: fzRemoteShare.password, path: fzRemotePath });
        const res = await fetch(`/ftp/list?${p.toString()}`);
        const result = await res.json();
        if (!result.ok) throw new Error(result.error || "errore sconosciuto");
        renderFzEntries("fzRemoteEntries", "fzRemoteFooter", result.entries, false, fzRemotePath !== "");
        fzLogAdd(`LIST /${fzRemotePath} — ${result.entries.length} elementi`);
        fzLoadRemoteTree(result.entries);
    } catch (e) {
        document.getElementById("fzRemoteEntries").innerHTML = `<div class="hud-mono" style="font-size:12px; color:var(--red);">Errore: ${e.message}</div>`;
        fzLogAdd(`Errore: ${e.message}`, true);
    }
}

// ---------- albero cartelle (livello genitore + figli della cartella corrente) ----------

function fzLocalParentPath(path) {
    if (!path) return null; // radice (elenco unità): nessun genitore
    const trimmed = path.endsWith("\\") ? path.slice(0, -1) : path;
    const idx = trimmed.lastIndexOf("\\");
    let parent = idx >= 0 ? trimmed.substring(0, idx) : "";
    if (parent.length === 2 && parent.endsWith(":")) parent += "\\";
    return parent;
}

function fzLocalCurrentName(path) {
    const trimmed = path.endsWith("\\") ? path.slice(0, -1) : path;
    const idx = trimmed.lastIndexOf("\\");
    return idx >= 0 ? trimmed.substring(idx + 1) : trimmed;
}

function fzRemoteParentPath(path) {
    if (!path) return null;
    const parts = path.split("/");
    parts.pop();
    return parts.join("/");
}

function fzRemoteCurrentName(path) {
    const parts = path.split("/");
    return parts[parts.length - 1];
}

function renderFzTreeFlat(container, entries, openFn) {
    const rows = entries.filter(e => e.is_dir).map(e =>
        `<div class="fz-tree-node" onclick='${openFn}(${JSON.stringify(e.name)})'>▤ ${e.name}</div>`
    );
    container.innerHTML = rows.join("") || `<div class="fz-tree-node" style="color:var(--text-faint); cursor:default;">—</div>`;
}

function renderFzTreeNested(container, siblings, currentName, children, siblingGoFn, childOpenFn) {
    const rows = [];
    for (const entry of siblings) {
        if (!entry.is_dir) continue;
        const isCurrent = entry.name === currentName;
        rows.push(`<div class="fz-tree-node ${isCurrent ? "current" : ""}" onclick='${siblingGoFn}(${JSON.stringify(entry.name)})'>▤ ${entry.name}</div>`);
        if (isCurrent) {
            for (const child of children) {
                if (!child.is_dir) continue;
                rows.push(`<div class="fz-tree-node child" onclick='${childOpenFn}(${JSON.stringify(child.name)})'>▤ ${child.name}</div>`);
            }
        }
    }
    container.innerHTML = rows.join("") || `<div class="fz-tree-node" style="color:var(--text-faint); cursor:default;">—</div>`;
}

async function fzLoadLocalTree(childEntries) {
    const container = document.getElementById("fzLocalTree");
    const parent = fzLocalParentPath(fzLocalPath);
    if (parent === null) {
        renderFzTreeFlat(container, childEntries, "fzLocalOpen");
        return;
    }
    try {
        const res = await fetch(`/local/list?path=${encodeURIComponent(parent)}`);
        const result = await res.json();
        if (!result.ok) throw new Error(result.error);
        renderFzTreeNested(container, result.entries, fzLocalCurrentName(fzLocalPath), childEntries, "fzLocalTreeGo", "fzLocalOpen");
    } catch (e) {
        container.innerHTML = `<div class="fz-tree-node" style="color:var(--red); cursor:default;">errore</div>`;
    }
}

async function fzLoadRemoteTree(childEntries) {
    const container = document.getElementById("fzRemoteTree");
    if (!fzRemoteShare) { container.innerHTML = ""; return; }
    const parent = fzRemoteParentPath(fzRemotePath);
    if (parent === null) {
        renderFzTreeFlat(container, childEntries, "fzRemoteOpen");
        return;
    }
    try {
        const p = new URLSearchParams({ ip: fzRemoteShare.ip, port: fzRemoteShare.port, password: fzRemoteShare.password, path: parent });
        const res = await fetch(`/ftp/list?${p.toString()}`);
        const result = await res.json();
        if (!result.ok) throw new Error(result.error);
        renderFzTreeNested(container, result.entries, fzRemoteCurrentName(fzRemotePath), childEntries, "fzRemoteTreeGo", "fzRemoteOpen");
    } catch (e) {
        container.innerHTML = `<div class="fz-tree-node" style="color:var(--red); cursor:default;">errore</div>`;
    }
}

function fzLocalTreeGo(name) {
    const parent = fzLocalParentPath(fzLocalPath);
    if (parent === null) fzLocalPath = name;
    else if (parent === "" || parent.endsWith("\\")) fzLocalPath = parent + name;
    else fzLocalPath = parent + "\\" + name;
    fzLoadLocal();
}

function fzRemoteTreeGo(name) {
    const parent = fzRemoteParentPath(fzRemotePath);
    fzRemotePath = parent ? `${parent}/${name}` : name;
    fzLoadRemote();
}

function renderFzEntries(containerId, footerId, entries, isLocal, canGoUp) {
    const container = document.getElementById(containerId);
    const rows = [];
    if (canGoUp) {
        rows.push(`<div class="ftp-entry" onclick="${isLocal ? "fzLocalUp()" : "fzRemoteUp()"}"><span class="ftp-entry-name">.. (su)</span></div>`);
    }
    if (entries.length === 0) {
        rows.push(`<div class="hud-mono" style="font-size:12px; color:var(--text-faint); padding:8px 4px;">cartella vuota</div>`);
    }
    let fileCount = 0, dirCount = 0, totalSize = 0;
    for (const entry of entries) {
        if (entry.is_dir) dirCount++; else { fileCount++; totalSize += entry.size; }
        const icon = entry.is_dir ? "▤" : "▢";
        const sizeText = entry.is_dir ? "" : formatBytes(entry.size);
        const nav = entry.is_dir
            ? `onclick='${isLocal ? "fzLocalOpen(" : "fzRemoteOpen("}${JSON.stringify(entry.name)})'`
            : "";
        const arrow = !entry.is_dir
            ? (isLocal
                ? `<span class="ftp-entry-arrow" title="carica sulla condivisione" onclick='fzUpload(${JSON.stringify(entry.name)}); event.stopPropagation();'>→</span>`
                : `<span class="ftp-entry-arrow" title="scarica sul PC" onclick='fzDownload(${JSON.stringify(entry.name)}); event.stopPropagation();'>←</span>`)
            : (!isLocal
                ? `<span class="ftp-entry-arrow" title="scarica tutta la cartella sul PC" onclick='fzDownload(${JSON.stringify(entry.name)}, true); event.stopPropagation();'>←</span>`
                : "");
        rows.push(`
            <div class="ftp-entry" ${nav}>
                <span class="ftp-entry-name">${icon} ${entry.name}</span>
                <span class="ftp-entry-size">${sizeText}</span>
                <span class="ftp-entry-date">${entry.modified || ""}</span>
                ${arrow}
            </div>
        `);
    }
    container.innerHTML = rows.join("");
    document.getElementById(footerId).textContent =
        `${fileCount} file e ${dirCount} cartelle — ${formatBytes(totalSize)} totali`;
}

function fzLocalOpen(name) {
    if (!fzLocalPath) {
        fzLocalPath = name; // scelta di un'unità (es. "C:\\"), già completa
    } else if (fzLocalPath.endsWith("\\")) {
        fzLocalPath += name;
    } else {
        fzLocalPath += "\\" + name;
    }
    fzLoadLocal();
}

function fzLocalUp() {
    if (!fzLocalPath) return;
    const trimmed = fzLocalPath.endsWith("\\") ? fzLocalPath.slice(0, -1) : fzLocalPath;
    const idx = trimmed.lastIndexOf("\\");
    let parent = idx >= 0 ? trimmed.substring(0, idx) : "";
    if (parent.length === 2 && parent.endsWith(":")) parent += "\\"; // radice unità, es. "C:" -> "C:\\"
    fzLocalPath = parent;
    fzLoadLocal();
}

function fzRemoteOpen(name) {
    fzRemotePath = fzRemotePath ? `${fzRemotePath}/${name}` : name;
    fzLoadRemote();
}

function fzRemoteUp() {
    const parts = fzRemotePath.split("/");
    parts.pop();
    fzRemotePath = parts.join("/");
    fzLoadRemote();
}

function setFzStatus(text) {
    document.getElementById("fzStatus").textContent = text;
}

async function fzUpload(filename) {
    if (!fzRemoteShare) { setFzStatus("Seleziona prima una condivisione remota."); return; }
    const localPath = fzLocalPath.endsWith("\\") ? fzLocalPath + filename : `${fzLocalPath}\\${filename}`;
    setFzStatus(`Caricamento di ${filename}...`);
    try {
        const res = await fetch("/local/upload-to-remote", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                local_path: localPath, remote_path: fzRemotePath,
                ip: fzRemoteShare.ip, port: fzRemoteShare.port, password: fzRemoteShare.password,
                share_name: fzRemoteShare.name,
            }),
        });
        const result = await res.json();
        setFzStatus(result.ok ? `${filename} caricato.` : `Errore: ${result.error}`);
        fzLogAdd(result.ok ? `STOR ${filename} — completato` : `STOR ${filename} — ${result.error}`, !result.ok);
        if (result.ok) fzLoadRemote();
    } catch (e) {
        setFzStatus(`Errore: ${e.message}`);
        fzLogAdd(`STOR ${filename} — ${e.message}`, true);
    }
}

async function fzDownload(filename, isDir = false) {
    if (!fzRemoteShare) return;
    const remotePath = fzRemotePath ? `${fzRemotePath}/${filename}` : filename;
    setFzStatus(isDir ? `Download della cartella ${filename} (puo' richiedere un po')...` : `Download di ${filename}...`);
    try {
        const res = await fetch("/local/download-from-remote", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                remote_path: remotePath, local_dir: fzLocalPath, is_dir: isDir,
                ip: fzRemoteShare.ip, port: fzRemoteShare.port, password: fzRemoteShare.password,
                share_name: fzRemoteShare.name,
            }),
        });
        const result = await res.json();
        setFzStatus(result.ok ? (isDir ? `Cartella ${filename} scaricata (${result.files} file).` : `${filename} scaricato.`) : `Errore: ${result.error}`);
        fzLogAdd(result.ok ? `RETR ${filename} — completato` : `RETR ${filename} — ${result.error}`, !result.ok);
        if (result.ok) fzLoadLocal();
    } catch (e) {
        setFzStatus(`Errore: ${e.message}`);
        fzLogAdd(`RETR ${filename} — ${e.message}`, true);
    }
}

// ---------- sistema ----------

let updateCheckResult = null;

async function checkForUpdate() {
    updateCheckResult = { checking: true };
    renderSistemaView(lastStatus);
    updateCheckResult = await runAction("check_update");
    markUpdateAvailable(!!updateCheckResult.update_available);
    renderSistemaView(lastStatus);
}

// Indicatore ambra su ingranaggio e voce "Impostazioni" quando c'e' una versione nuova
function markUpdateAvailable(on) {
    document.getElementById("gearButton").classList.toggle("has-update", on);
    const nav = document.querySelector('.app-nav-item[data-view="sistema"]');
    if (nav) nav.classList.toggle("has-update", on);
}

// Controllo automatico: all'avvio e ogni mezz'ora, senza che l'utente faccia nulla
const UPDATE_RECHECK_MS = 30 * 60 * 1000;
async function autoCheckUpdate() {
    if (updateCheckResult && (updateCheckResult.applying || updateCheckResult.checking)) return;
    const result = await runAction("check_update");
    if (updateCheckResult && updateCheckResult.applying) return;
    updateCheckResult = result;
    markUpdateAvailable(!!result.update_available);
    if (currentView === "sistema" && lastStatus) renderSistemaView(lastStatus);
}
setTimeout(autoCheckUpdate, 6000);
setInterval(autoCheckUpdate, UPDATE_RECHECK_MS);

async function applyUpdate(zipUrl) {
    if (!await hudConfirm("Il PC si riavvierà per installare l'aggiornamento. Continuare?")) return;
    updateCheckResult = { applying: true };
    renderSistemaView(lastStatus);
    const result = await runAction("start_update", { zip_url: zipUrl });
    if (!result.ok) {
        await hudAlert("Aggiornamento fallito: " + (result.error || "errore sconosciuto"));
        updateCheckResult = null;
        renderSistemaView(lastStatus);
    }
    // se ok l'avanzamento arriva da status.json; a fine download il programma si riavvia da solo
}

// ---------- collegamento del telefono con codice QR ----------

async function showPairQr() {
    const result = await runAction("pair_qr");
    if (!result.ok) { await hudAlert(result.error || "Codice QR non disponibile"); return; }

    const backdrop = document.createElement("div");
    backdrop.className = "hud-dialog-backdrop";
    const box = document.createElement("div");
    box.className = "hud-dialog";
    box.style.width = "min(380px, 90vw)";

    const title = document.createElement("div");
    title.className = "hud-dialog-message";
    title.textContent = "Apri Connexus sul telefono e inquadra questo codice";
    const qr = document.createElement("div");
    qr.style.cssText = "background:#fff; padding:6px; margin:6px auto 12px; width:max-content; max-width:100%;";
    qr.innerHTML = result.svg;
    const svg = qr.querySelector("svg");
    if (svg) { svg.style.display = "block"; svg.style.width = "240px"; svg.style.height = "240px"; }
    const note = document.createElement("div");
    note.className = "hud-mono";
    note.style.cssText = "font-size:11px; color:var(--text-dim); margin-bottom:14px; line-height:1.5;";
    note.textContent = `${result.name} · ${result.ip} — il codice contiene la chiave di accesso: non mostrarlo ad altri. Si chiude da solo tra 2 minuti.`;

    const actions = document.createElement("div");
    actions.className = "hud-dialog-actions";
    const close = document.createElement("button");
    close.className = "hud-button";
    close.textContent = "CHIUDI";
    const dismiss = () => { clearTimeout(timer); backdrop.remove(); };
    close.addEventListener("click", dismiss);
    const timer = setTimeout(dismiss, 120000);
    actions.appendChild(close);
    box.append(title, qr, note, actions);
    backdrop.appendChild(box);
    document.body.appendChild(backdrop);
}

// ---------- programmi esterni (Parsec, ProtonVPN sul PC) ----------

async function launchExternalApp(action) {
    const result = await runAction(action);
    await hudAlert(result.message || result.error || "Fatto");
}

async function setupExternalApps() {
    const cfg = await runAction("apps_get");
    if (!cfg.parsec) { await hudAlert(cfg.error || "Impostazioni non disponibili"); return; }
    const peer = await hudPrompt(
        "ID Parsec del computer a cui collegarti (vuoto = cancella)", cfg.parsec.peer_id || "");
    if (peer === null) return;
    const payload = { parsec_peer_id: peer };
    if (!cfg.parsec.found) {
        const path = await hudPrompt(
            "Parsec non trovato: percorso di parsecd.exe (vuoto = ricerca automatica)", cfg.parsec.custom_path || "");
        if (path === null) return;
        payload.parsec_path = path;
    }
    if (!cfg.protonvpn.found) {
        const path = await hudPrompt(
            "ProtonVPN non trovato: percorso di ProtonVPN.Launcher.exe (vuoto = ricerca automatica)",
            cfg.protonvpn.custom_path || "");
        if (path === null) return;
        payload.protonvpn_path = path;
    }
    const result = await runAction("apps_set", payload);
    await hudAlert(result.message || result.error || "Fatto");
    loadStatus();
}

function renderSistemaView(status) {
    let updateValue = `versione ${status.app_version}`;
    let updateActions = `<button class="hud-button" onclick="checkForUpdate()">CONTROLLA AGGIORNAMENTI</button>`;
    let updateDot = "on";
    if (updateCheckResult) {
        if (updateCheckResult.checking) {
            updateValue = `versione ${status.app_version} — controllo in corso...`;
            updateActions = "";
        } else if (updateCheckResult.applying && !status.update_progress) {
            updateValue = "avvio dell'aggiornamento...";
            updateActions = "";
            updateDot = "warn";
        } else if (updateCheckResult.update_available) {
            updateValue = `versione ${status.app_version} — disponibile ${updateCheckResult.version}`;
            updateActions = `<button class="hud-button" onclick="applyUpdate('${updateCheckResult.zip_url}')">AGGIORNA ORA</button>`;
            updateDot = "warn";
        } else {
            updateValue = `versione ${status.app_version} — già aggiornato`;
        }
    }

    // l'avanzamento vero arriva dal server (status.json): vale anche se la dashboard si riapre a meta'
    const up = status.update_progress || {};
    if (up.phase === "download") {
        const mb = n => (n / 1048576).toFixed(1);
        const pct = up.total ? Math.min(100, Math.round(up.downloaded * 100 / up.total)) : 0;
        updateValue = up.total
            ? `scaricamento ${mb(up.downloaded)} MB di ${mb(up.total)} MB (${pct}%)`
            : `scaricamento ${mb(up.downloaded)} MB...`;
        updateActions = `<div class="hud-progress"><div style="width:${pct}%"></div></div>`;
        updateDot = "warn";
    } else if (up.phase === "install") {
        updateValue = "installazione in corso, il programma si riavvia tra poco...";
        updateActions = "";
        updateDot = "warn";
    } else if (up.phase === "error") {
        updateValue = `aggiornamento fallito: ${up.error}`;
        updateDot = "warn";
    }

    const cards = [
        statCard(
            "servizio elevato · sblocco uac / schermata di blocco da remoto", "Servizio Windows",
            status.service_installed ? "installato e attivo" : "non installato",
            status.service_installed ? "on" : "warn"
        ),
        statCard(
            "collegamento · senza scrivere IP e token", "Collega un telefono",
            "inquadra il codice QR con l'app Connexus",
            "on",
            `<button class="hud-button" onclick="showPairQr()">MOSTRA QR</button>`
        ),
        statCard(
            "programmi sul pc · avviabili anche dal telefono", "Parsec e ProtonVPN",
            `Parsec: ${status.parsec_found ? (status.parsec_peer_set ? "pronto" : "manca l'ID") : "non trovato"} — `
                + `ProtonVPN: ${status.vpn_found ? "trovato" : "non trovato"}`,
            (status.parsec_found && status.parsec_peer_set) || status.vpn_found ? "on" : "off",
            `<button class="hud-button" onclick="launchExternalApp('launch_parsec')">AVVIA PARSEC</button> `
                + `<button class="hud-button" onclick="launchExternalApp('launch_vpn')">AVVIA PROTONVPN</button> `
                + `<button class="hud-button" onclick="setupExternalApps()">IMPOSTA</button>`
        ),
        statCard(
            "trova dispositivo · relay firebase", "Abbinamento account",
            status.account_paired ? "abbinato, in ascolto" : "non abbinato — apri 'Trova dispositivo' dal telefono",
            status.account_paired ? "on" : "warn"
        ),
        statCard(
            "schermo pc (in uscita) + projector (in entrata) · avviati dal telefono", "Condivisione schermo",
            `Schermo PC: ${status.screen_viewers > 0 ? status.screen_viewers + " spettatori" : "nessuno spettatore"} — `
                + `Projector: ${status.projector_active ? "in ricezione" : "fermo"}`,
            (status.screen_viewers > 0 || status.projector_active) ? "on" : "off",
            status.projector_active
                ? `<button class="hud-button danger" onclick="runAction('stop_projector').then(loadStatus)">CHIUDI FINESTRA PROJECTOR</button>`
                : ""
        ),
        statCard(
            "nega nuove connessioni e interrompe quelle in corso · di default spento, sempre accessibile", "Blocco accesso remoto schermo",
            status.remote_screen_blocked ? "bloccato — il telefono non può collegarsi" : "sbloccato — accesso libero dal telefono",
            status.remote_screen_blocked ? "warn" : "on",
            `<button class="hud-button ${status.remote_screen_blocked ? "" : "danger"}"
                     onclick="runAction('set_remote_screen_blocked', {enabled: ${!status.remote_screen_blocked}}).then(loadStatus)">
                ${status.remote_screen_blocked ? "SBLOCCA" : "BLOCCA ORA"}
             </button>`
        ),
        statCard(
            "virtual camera (telefono→pc) + camera uvc (pc→telefono) · avviate dal telefono", "Webcam",
            `Virtual Camera: ${status.virtualcam_error ? status.virtualcam_error : (status.virtualcam_active ? "attiva" : "non attiva")} — `
                + `Camera UVC: ${status.uvccam_active ? "in streaming (cam " + status.uvccam_device + ")" : "non attiva"}`,
            status.virtualcam_error ? "warn" : ((status.virtualcam_active || status.uvccam_active) ? "on" : "off"),
            (status.virtualcam_active ? `<button class="hud-button danger" onclick="runAction('stop_virtualcam').then(loadStatus)">FERMA VIRTUAL CAM</button>` : "")
                + (status.uvccam_active ? `<button class="hud-button danger" onclick="runAction('stop_uvccam').then(loadStatus)">FERMA CAMERA UVC</button>` : "")
        ),
        statCard(
            "nega nuove connessioni e interrompe quelle in corso · di default spento, sempre accessibile", "Blocco accesso remoto webcam",
            status.remote_webcam_blocked ? "bloccato — il telefono non può collegarsi" : "sbloccato — accesso libero dal telefono",
            status.remote_webcam_blocked ? "warn" : "on",
            `<button class="hud-button ${status.remote_webcam_blocked ? "" : "danger"}"
                     onclick="runAction('set_remote_webcam_blocked', {enabled: ${!status.remote_webcam_blocked}}).then(loadStatus)">
                ${status.remote_webcam_blocked ? "SBLOCCA" : "BLOCCA ORA"}
             </button>`
        ),
        statCard("aggiornamenti · github releases", "Versione PC", updateValue, updateDot, updateActions),
    ];
    if (!status.service_installed) {
        cards.push(`
            <div class="hud-panel">
                <div class="hud-panel-header"><span class="hud-eyebrow">come installarlo</span></div>
                <div class="hud-mono" style="font-size:11px; color:var(--text-dim); line-height:1.6;">
                    Esegui <b style="color:var(--white)">install_service.bat</b> nella cartella pc-server come amministratore.
                    Serve solo per sbloccare lo schermo del PC da remoto quando compare una finestra UAC.
                </div>
            </div>
        `);
    }
    document.getElementById("sistemaCards").innerHTML = cards.join("");
}

// ---------- trova dispositivo ----------

function formatLastSeen(iso) {
    if (!iso) return null;
    return new Date(iso).getTime();
}

async function loadDevices() {
    const result = await runAction("list_devices");
    const container = document.getElementById("deviceRows");
    if (!result.devices) {
        container.innerHTML = `<div class="hud-panel hud-mono" style="color:var(--amber); font-size:12px;">account non abbinato: apri "Trova dispositivo" dal telefono almeno una volta</div>`;
        return;
    }
    if (result.devices.length === 0) {
        container.innerHTML = `<div class="hud-panel hud-mono" style="color:var(--text-dim); font-size:12px;">nessun dispositivo registrato ancora</div>`;
        return;
    }
    const ownId = lastStatus ? lastStatus.own_device_id : null;
    container.innerHTML = result.devices
        .sort((a, b) => (a.type || "").localeCompare(b.type || ""))
        .map(device => renderDeviceRow(device, ownId))
        .join("");
}

function renderDeviceRow(device, ownId) {
    const isThisPc = device.id === ownId;
    const icon = device.type === "pc" ? "▣" : "▤";
    const loc = device.lastLocation;
    let locationHtml = `<span style="color:var(--text-faint);">posizione non ancora richiesta</span>`;
    if (loc && typeof loc.lat === "number" && typeof loc.lng === "number") {
        const when = loc.timestamp ? new Date(loc.timestamp).toLocaleString("it-IT") : "";
        locationHtml = `<a href="https://www.google.com/maps?q=${loc.lat},${loc.lng}" target="_blank" rel="noopener">${loc.lat.toFixed(4)}, ${loc.lng.toFixed(4)}</a>${when ? " — " + when : ""}`;
    }

    let onlineHtml = "";
    if (device.type === "pc") {
        const lastSeenMs = formatLastSeen(device.lastSeen);
        const online = lastSeenMs && (Date.now() - lastSeenMs) < PC_ONLINE_THRESHOLD_MS;
        onlineHtml = `<div class="hud-row-detail" style="color:${online ? "var(--green)" : "var(--red)"};">● ${online ? "online" : "offline"}</div>`;
    }

    const alarmActive = !!device.alarmActive;

    return `
        <div class="hud-row">
            <div class="hud-row-main">
                <div class="hud-row-name" onclick="renameDevicePrompt('${device.id}', ${JSON.stringify(device.name || "dispositivo")})">
                    ${icon} ${device.name || "dispositivo"}${isThisPc ? " (questo PC)" : ""}
                </div>
                ${onlineHtml}
                <div class="hud-row-detail">${locationHtml}</div>
            </div>
            <div class="hud-row-actions">
                <button class="hud-button" onclick="runAction('device_command', {device_id:'${device.id}', command:'locate'})">LOCALIZZA</button>
                <button class="hud-button ${alarmActive ? "danger" : ""}"
                        onclick="runAction('device_command', {device_id:'${device.id}', command:'${alarmActive ? "alarm_stop" : "alarm_start"}'}).then(loadDevices)">
                    ${alarmActive ? "FERMA ALLARME" : "SUONA ALLARME"}
                </button>
                ${!isThisPc ? `<button class="hud-button danger" onclick="removeDevicePrompt('${device.id}', ${JSON.stringify(device.name || "dispositivo")})">RIMUOVI</button>` : ""}
            </div>
        </div>
    `;
}

async function renameDevicePrompt(deviceId, currentName) {
    const name = await hudPrompt("Rinomina dispositivo:", currentName);
    if (name && name.trim()) {
        runAction("rename_device", { device_id: deviceId, name: name.trim() }).then(loadDevices);
    }
}

async function removeDevicePrompt(deviceId, name) {
    if (await hudConfirm(`Rimuovere "${name}" dall'elenco?`)) {
        runAction("remove_device", { device_id: deviceId }).then(loadDevices);
    }
}

// ---------- polling stato ----------

async function loadStatus() {
    try {
        const res = await fetch("/status.json", { cache: "no-store" });
        const status = await res.json();
        lastStatus = status;
        renderTopbar(status);
        if (currentView === "overview") renderStatCards(status);
        if (currentView === "rete" && currentReteSubview === "filezilla") { fzRefreshShares(); updatePcShareUI(status); }
        if (currentView === "sistema") renderSistemaView(status);
        if (currentView === "tv") {
            document.getElementById("tvPairStatus").textContent = status.tv_paired
            ? `TV abbinata: ${status.tv_name || status.tv_ip || ""}`.trim()
            : (status.tv_ip ? `TV non abbinata (${status.tv_name || status.tv_ip})` : "Nessuna TV scelta");
            if (currentTvSubview === "condividi") updateTvShareUI(status);
            if (currentTvSubview === "schermo") updateTvScreenUI(status);
        }
    } catch (e) {
        document.getElementById("systemStatus").textContent = "NON RAGGIUNGIBILE";
        document.getElementById("systemDot").className = "hud-dot off";
    }
}

loadStatus();
tickClock();
setInterval(loadStatus, POLL_INTERVAL_MS);
setInterval(tickClock, 1000);
