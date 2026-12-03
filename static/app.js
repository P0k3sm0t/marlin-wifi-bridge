const el = (name) => document.getElementById(name);
const phases = {
    preparing: "Preparing", running: "Running", cancelling: "Cancelling",
    reconnecting: "Reconnecting to Marlin", finished: "Finished", failed: "Failed", cancelled: "Cancelled", stopped: "Stopped"
};
const fileEndpoints = {live: "/api/print", sd: "/api/sd/upload", esp: "/api/esp-sd/print"};
const fileListEndpoints = {server: "/api/files", sd: "/api/sd", esp: "/api/esp-sd/files"};
const cardPhases = {uploading: "Uploading to ESP32 SD", starting: "Waiting for the ESP32",
    checking: "Checking G-code on ESP32 SD", printing: "Printing from ESP32 SD",
    copying: "Copying to printer SD", verifying: "Verifying the printer SD copy"};

let state = null;
let needsLogin = false;
let refreshing = false;
let printerOperation = false;
let fileView = "server";
let libraries = {server: [], sd: [], esp: []};
let sdLoaded = false;
let espLoaded = false;
let readingEspEstimates = false;
let selectedPath = null;
const selectedStorage = {sd: null, esp: null};
let pendingFile = null;
let fileOperation = false;
let fileQueries = {server: 0, sd: 0, esp: 0};

async function request(path, data, method) {
    const form = data instanceof FormData;
    const response = await fetch(path, {
        method: method || (data === undefined ? "GET" : "POST"),
        headers: data === undefined || form ? {} : {"Content-Type": "application/json"},
        body: data === undefined ? undefined : (form ? data : JSON.stringify(data))
    });
    const parsed = response.status === 204 ? null : await response.json();
    if (!response.ok) {
        const error = new Error(parsed?.error || response.statusText);
        error.status = response.status;
        throw error;
    }
    return parsed;
}

function notice(text, error = false) {
    const box = el("notice");
    box.hidden = !text;
    box.textContent = text;
    box.classList.toggle("error", error);
}

function fileFeedback(text, error = false) {
    const message = el("file-feedback");
    message.hidden = !text;
    message.textContent = text;
    message.classList.toggle("error", error);
}

function printerReady() {
    return Boolean(state?.connected && !state.active && !state.operation && !printerOperation && !fileOperation);
}

async function printerAction(work, success = "") {
    if (printerOperation || fileOperation) return;
    printerOperation = true;
    syncControls();
    notice("");
    try {
        await work();
        if (success) notice(success);
    } catch (error) {
        notice(error.message, true);
    } finally {
        await refresh();
        printerOperation = false;
        syncControls();
    }
}

function duration(seconds) {
    if (seconds == null) return "—";
    seconds = Math.max(0, Math.floor(seconds));
    return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
        .map(value => String(value).padStart(2, "0")).join(":");
}

function sizeLabel(bytes) {
    if (bytes == null) return "—";
    if (bytes < 1024) return bytes + " B";
    if (bytes < 1048576) return (bytes / 1024).toFixed(1) + " KiB";
    return (bytes / 1048576).toFixed(1) + " MiB";
}

function openViewer(event) {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    window.open(event.currentTarget.href, "_blank", "popup,noopener,width=940,height=650");
}

function metric(label, value, detail) {
    const box = document.createElement("div");
    box.className = "metric";
    const caption = document.createElement("span");
    caption.textContent = label;
    const number = document.createElement("strong");
    number.textContent = value;
    box.append(caption, number);
    if (detail) {
        const text = document.createElement("small");
        text.textContent = detail;
        box.append(text);
    }
    return box;
}

function syncControls() {
    const ready = printerReady();
    const liveClimate = state?.active && state.job?.climate_available && !printerOperation && !fileOperation;
    for (const control of document.querySelectorAll("[data-idle]")) control.disabled = !ready;
    el("motion-controls").disabled = !ready;
    el("climate-controls").disabled = !ready && !liveClimate;
    el("cooldown").disabled = !ready && !liveClimate;
    if (typeof syncSettings === "function") syncSettings(ready);
    el("connect").disabled = needsLogin || !state || state.active || Boolean(state.operation) || printerOperation || fileOperation;
    const tool = state?.temperatures.tool;
    const hot = tool?.actual >= 170;
    for (const button of document.querySelectorAll("[data-extrude]")) button.disabled = !hot;
    el("extruder-hint").hidden = hot;
    const stable = hot && tool.target >= 170 && Math.abs(tool.actual - tool.target) < 3;
    el("filament-controls").disabled = !ready || !stable;
    el("filament-status").textContent = state?.operation === "filament load" ? "Choose Continue on the printer screen after purging." :
        state?.operation === "filament unload" ? "Unloading filament…" :
        state?.active ? "Available when the printer is idle." :
        state?.connected && !stable ? "Set the hotend to at least 170 °C and wait for it to stabilize." : "";
    const cardPrint = state?.job?.mode === "sd_print" && state.job.phase === "running";
    el("babystep-controls").disabled = !state?.connected || Boolean(state.operation) || printerOperation || fileOperation ||
        (state.active && (!cardPrint || Boolean(state.job?.interaction)));
    el("babystep-note").textContent = state?.active && state.job.mode === "live" ? "Use the printer screen during buffered live printing" : "Temporary Z adjustment";
    const interaction = state?.job?.interaction;
    const controls = Boolean(state?.active && state.job?.print_controls);
    const blocked = printerOperation || fileOperation;
    el("pause-job").hidden = el("color-job").hidden = !controls;
    el("pause-job").disabled = el("color-job").disabled = blocked || Boolean(interaction);
    el("start-job").hidden = !controls || !interaction;
    el("start-job").disabled = blocked || interaction?.stage !== "waiting";
    el("cancel").disabled = blocked || ["working", "waiting"].includes(interaction?.stage);
    el("cancel").title = ["working", "waiting"].includes(interaction?.stage) ? "Finish the printer prompt to enable Cancel." : "";
    syncFileActions();
}

function interactionStatus(interaction) {
    if (!interaction) return "";
    const color = interaction.kind === "color";
    if (interaction.stage === "queued") return color ? "Color change queued" : "Pause queued";
    if (interaction.step === "T") return "Use the TFT to complete the filament sensor prompt.";
    if (interaction.stage !== "waiting") return color ? "Changing filament" : "Parking or resuming";
    if (interaction.step === "H") return "Nozzle cooled. Select Start to reheat.";
    if (interaction.step === "U") return "Check the purge, then select Start to resume.";
    return color ? "Load the new filament, then select Start." : "Paused. Select Start to resume.";
}

function showPosition(position, status) {
    for (const axis of ["x", "y", "z"]) {
        const value = position?.[axis];
        el("position-" + axis).textContent = Number.isFinite(value) ? value.toFixed(2) : "—";
    }
    el("position-note").textContent = status;
}

function render(current) {
    const previous = state;
    state = current;
    const job = current.job;
    const binary = job?.mode === "sd";
    const cardPrint = job?.mode === "sd_print";
    const espPrint = job?.mode === "esp_card";
    const espCopy = job?.mode === "esp_copy";
    const espJob = espPrint || espCopy;
    el("printer-name").textContent = current.printer_name || "Marlin printer";
    if (current.bridge) {
        const bridge = new URL(current.bridge);
        if (bridge.protocol === "socket:" && bridge.hostname) {
            const base = "http://" + bridge.hostname + "/";
            const deviceLink = el("esp3d-link");
            const settingsLink = el("esp-settings-link");
            deviceLink.href = base;
            settingsLink.href = base + "?maintenance=1";
            deviceLink.hidden = settingsLink.hidden = false;
        }
    }
    const progress = job ? Math.min(100, Math.max(0, 100 * job.offset / Math.max(job.size, 1))) : 0;
    const label = el("connection-label");
    label.textContent = current.active && !current.connected ? (espJob ? "ESP32 card job" : "ESP32 transfer") :
        current.connected ? "Marlin connected" : "Disconnected";
    label.classList.toggle("online", current.connected);
    label.classList.toggle("transfer", current.active && !current.connected);
    el("connect").textContent = current.connected ? "Disconnect" : "Connect";
    el("job-name").textContent = job?.name || "No active job";
    el("job-mode").textContent = job ? (binary ? "Binary SD upload" : cardPrint ? "Printer SD print" :
        espPrint ? "ESP32 SD print" : espCopy ? "ESP32 to printer SD" : "Buffered live print") : "";
    const jobStatus = job ? (job.error || job.control_error || interactionStatus(job.interaction) || (espJob && current.active &&
        (current.message || cardPhases[job.card_phase])) || phases[job.phase]) :
        (current.message || "Choose a file to print or send to the SD card.");
    el("job-state").textContent = job?.marlin_activity && !job.interaction ? jobStatus + " · " + job.marlin_activity : jobStatus;
    el("job-progress").hidden = !job;
    el("job-progress").textContent = progress.toFixed(1) + "%";
    el("progress-bar").hidden = !job;
    el("progress-bar").value = progress;
    const canCancel = espJob ? ["checking", "printing", "copying"].includes(job.card_phase) :
        (job?.mode === "live" || cardPrint) && ["preparing", "running"].includes(job.phase);
    el("cancel").textContent = espCopy ? "Cancel transfer" : "Cancel print";
    el("cancel").hidden = !(current.active && canCancel);
    const eta = ["Est. remaining", duration(job?.time_left),
        job?.time_left_source === "marlin" ? "From Marlin" :
        job?.time_left_source === "progress" ? "From file progress" : ""];
    const stats = !job ? [] : binary ? [
        ["Elapsed", duration(job.elapsed)],
        ["Transfer ETA", duration(job.phase === "finished" ? 0 : job.time_left)],
        ["Transfer rate", job.transfer_rate || "—"],
        ["SD filename", job.sd_name || "—"]
    ] : espCopy ? [
        ["Elapsed", duration(job.elapsed)],
        ["Copied", sizeLabel(job.offset) + " / " + sizeLabel(job.size)],
        ["SD filename", job.sd_name || "—"],
        ["Retries", job.retries ?? 0]
    ] : espPrint ? [
        ["Elapsed", duration(job.elapsed)], eta,
        [job.card_phase === "uploading" ? "Sent to ESP32 SD" : "Read from ESP32 SD", sizeLabel(job.offset) + " / " + sizeLabel(job.size)]
    ] : cardPrint ? [
        ["Tracked elapsed", duration(job.elapsed)], eta,
        ["Read from SD", sizeLabel(job.offset) + " / " + sizeLabel(job.size)]
    ] : [
        ["Elapsed", duration(job.elapsed)], ["Est. remaining", duration(job.time_left), job.time_left == null ? "" : "From slicer"],
        ["Layer", job.total_layers ? (job.layer ?? 0) + " / " + job.total_layers : "—"],
        ["Z height", job.height != null ? job.height + " mm" : "—"],
        ["Feedrate", job.feedrate != null ? job.feedrate + " mm/s" : "—"],
        ["Filament used", job.filament != null ? job.filament.toFixed(3) + " m" : "—"],
        ["Wi-Fi waits ≥100 ms", (job.wifi_waits ?? 0) + " · " + (job.wifi_wait_ms ?? 0) + " ms"]
    ];
    el("job-stats").replaceChildren(...stats.map(pair => metric(...pair)));
    const espOwnsPrinter = current.active && !current.connected;
    const liveClimate = espOwnsPrinter && (job?.climate_available || (espJob && job?.telemetry_available));
    const fresh = liveClimate && job.climate_fresh;
    el("temperature-note").textContent = liveClimate ? (fresh ? "Live from Marlin" : "Waiting for live readings") :
        espOwnsPrinter || (espJob && current.active) ? "Last measured before transfer" : "";
    const temperatures = [["Hotend", "tool"], ["Bed", "bed"]].map(([name, key]) => {
        const t = current.temperatures[key];
        const target = espOwnsPrinter && !fresh ? (job?.targets?.[key] ?? t?.target) : t?.target;
        return metric(name, t && (!liveClimate || fresh) ? t.actual.toFixed(1) + " °C" : "—", target != null ? "Target " + target + " °C" : "");
    });
    const fan = (espOwnsPrinter ? (job?.fan_live ?? job?.fan) : null) ?? current.fan;
    const fanStatus = (cardPrint || (espJob && job?.telemetry_available)) && current.active ? {
        marlin: "Reported by Marlin", gcode: "Estimated from G-code", acknowledged: "Accepted by Marlin"
    }[current.fan_source] ?? "Waiting for fan status" : job?.fan_live_source === "marlin" && current.active ? "Reported by Marlin" : "";
    el("temperature").replaceChildren(...temperatures, metric("Part fan target", fan == null ? "—" : fan + "%", fanStatus));
    showPosition(current.position, current.position ? "Live from Marlin" :
        current.connected || job?.telemetry_available ? "Waiting for position" :
        current.active ? "ESP32 owns the connection" : "Disconnected");
    renderTerminal();
    syncControls();
    if (previous?.active && !current.active && (binary || cardPrint || espCopy)) {
        sdLoaded = false;
        if (fileView === "sd" && current.connected) loadFiles("sd");
    }
    if (fileView === "sd" && !current.active && current.connected && previous && !previous.connected && !sdLoaded) {
        loadFiles("sd");
    }
    if (previous?.esp_sd_available && !current.esp_sd_available) {
        libraries.esp = [];
        selectedStorage.esp = null;
        espLoaded = false;
        ++fileQueries.esp;
        if (fileView === "esp") renderFiles();
    } else if (fileView === "esp" && current.esp_sd_available &&
        (!previous?.esp_sd_available || (previous?.active && !current.active && espJob))) {
        loadFiles("esp");
    }
    if (previous?.job?.name !== job?.name && fileView === "server" && !fileOperation) loadFiles("server", true);
}

function renderTerminal() {
    if (!state || el("dashboard").hidden) return;
    const box = el("terminal-lines");
    const lines = state.terminal.filter(line =>
        el("poll-lines").checked || !/^(?:M105\b|M27\b|M114 R$|Not SD printing$|ok (?:T:|P\d+ B\d+))/.test(line.line)
    ).map(line => ({send: ">", receive: "<", host: "·"}[line.direction] || "·") + " " + line.line).join("\n");
    if (lines === box.textContent) return;
    const atBottom = box.scrollHeight - box.clientHeight - box.scrollTop < 40;
    box.textContent = lines;
    if (atBottom) box.scrollTop = box.scrollHeight;
}

async function refresh() {
    if (refreshing || needsLogin) return;
    refreshing = true;
    try {
        const first = !state;
        const current = await request("/api/state");
        el("navigation").hidden = false;
        el("workspace").hidden = false;
        render(current);
        if (typeof syncCamera === "function") syncCamera();
        if (typeof syncPreferences === "function") syncPreferences();
        if (first) loadFiles("server");
    } catch (error) {
        state = null;
        showPosition(null, "Disconnected");
        el("connection-label").classList.remove("online", "transfer");
        if (error.status === 401) {
            needsLogin = true;
            el("login-panel").hidden = false;
            el("navigation").hidden = true;
            el("workspace").hidden = true;
            el("connect").disabled = true;
            el("connection-label").textContent = "Sign-in required";
        } else {
            el("connection-label").textContent = "Server unavailable";
        }
        syncControls();
        if (typeof syncCamera === "function") syncCamera();
    } finally {
        refreshing = false;
    }
}

function selection() {
    return pendingFile || libraries.server.find(file => file.path === selectedPath);
}

function storageSelection(view) {
    return libraries[view].find(file => file.name === selectedStorage[view]);
}

function syncFileActions() {
    const server = fileView === "server";
    const esp = fileView === "esp";
    const visibleFile = server ? selection() : storageSelection(fileView);
    const espReady = Boolean(state?.esp_sd_available);
    const canUseStored = espReady && Boolean(visibleFile?.size) && printerReady();
    el("selection-name").textContent = visibleFile?.name || "Select a file";
    el("selection-detail").textContent = visibleFile ? sizeLabel(visibleFile.size) +
        (visibleFile.estimated_print_time == null ? "" : " · Est. " + duration(visibleFile.estimated_print_time)) +
        (server ? (pendingFile ? " · Ready to upload" : " · On server") : esp ? " · ESP32 Storage" : " · Printer SD") : "";
    el("save-file").hidden = !pendingFile || !server;
    el("save-file").disabled = fileOperation;
    el("clear-file").hidden = !pendingFile || !server;
    el("clear-file").disabled = fileOperation;
    el("binary-file").disabled = !visibleFile || !printerReady();
    el("live-file").disabled = !visibleFile || !printerReady();
    el("esp-sd-file").disabled = !visibleFile || !printerReady() || !espReady;
    el("upload-esp-file").disabled = !canUseStored;
    el("esp-sd-availability").hidden = espReady || !server;
    el("binary-file").hidden = !server || !state?.compressed_transfers;
    el("live-file").hidden = !server || !state?.compressed_transfers;
    el("esp-sd-file").hidden = !server;
    el("upload-esp-file").hidden = !server;
    el("print-sd-file").hidden = fileView !== "sd";
    el("print-sd-file").disabled = !visibleFile || !printerReady();
    for (const id of ["print-esp-file", "copy-esp-file"]) {
        el(id).hidden = !esp;
        el(id).disabled = !canUseStored;
    }
    el("refresh-files").disabled = fileOperation || (fileView === "sd" && !printerReady()) ||
        (esp && (!espReady || state?.active));
    el("browse-file").disabled = fileOperation;
    el("view-server").disabled = fileOperation;
    el("view-sd").disabled = fileOperation;
    el("view-esp").disabled = fileOperation || !espReady;
    const download = server ? visibleFile?.refs?.download : visibleFile?.download;
    el("download-file").hidden = !download;
    el("download-file").textContent = server || esp ? "Download" : "Download server copy";
    const downloadReady = download && (!esp || printerReady());
    el("download-file").setAttribute("aria-disabled", String(Boolean(download) && !downloadReady));
    if (downloadReady) el("download-file").href = download;
    else el("download-file").removeAttribute("href");
    el("delete-file").hidden = server ? !visibleFile?.refs : !visibleFile;
    el("delete-file").disabled = server ? fileOperation || Boolean(state?.active) : !printerReady();
}

function renderFiles() {
    const server = fileView === "server";
    const esp = fileView === "esp";
    const loaded = server || (esp ? espLoaded : sdLoaded);
    const query = el("file-search").value.trim().toLocaleLowerCase();
    const filtered = libraries[fileView].filter(file => (file.path || file.name).toLocaleLowerCase().includes(query));
    el("view-server").setAttribute("aria-pressed", String(server));
    el("view-sd").setAttribute("aria-pressed", String(fileView === "sd"));
    el("view-esp").setAttribute("aria-pressed", String(esp));
    el("file-count").textContent = query ? filtered.length + " of " + libraries[fileView].length + " files" :
        (loaded ? filtered.length + (filtered.length === 1 ? " file" : " files") : esp ? "ESP32 Storage" : "Printer storage");
    const container = el("file-list");
    const oldScroll = container.scrollTop;
    const rows = filtered.map(file => {
        const row = document.createElement("button");
        row.className = "file-row";
        const left = document.createElement("span");
        const name = document.createElement("strong");
        name.textContent = file.name;
        left.append(name);
        if (file.path && file.path !== file.name) {
            const folder = document.createElement("small");
            folder.textContent = file.path.slice(0, -(file.name.length + 1));
            left.append(folder);
        }
        const size = document.createElement("span");
        size.className = "file-size";
        size.textContent = sizeLabel(file.size);
        const estimate = document.createElement("span");
        estimate.className = "file-estimate";
        estimate.textContent = duration(file.estimated_print_time);
        if (file.estimated_print_time == null) estimate.title = "Print time estimate unavailable";
        row.append(left, estimate, size);
        row.type = "button";
        row.setAttribute("aria-pressed", String(server ? !pendingFile && selectedPath === file.path : selectedStorage[fileView] === file.name));
        row.addEventListener("click", () => {
            if (fileOperation) return;
            if (server) {
                pendingFile = null;
                selectedPath = file.path;
            } else selectedStorage[fileView] = file.name;
            fileFeedback("");
            for (const button of container.querySelectorAll("button")) button.setAttribute("aria-pressed", String(button === row));
            syncFileActions();
        });
        return row;
    });
    if (!rows.length) {
        const empty = document.createElement("p");
        empty.className = "files-empty";
        empty.textContent = query ? "No matching files." : server ? "Add a G-code file or send one from OrcaSlicer." :
            esp ? (espLoaded ? "The ESP32 card has no G-code files." : state?.esp_sd_available ?
                "Refresh to read the ESP32 card when the printer is idle." : "ESP32 SD card unavailable.") :
            sdLoaded ? "The printer SD card is empty." : "Connect the idle printer and refresh to read the SD card.";
        rows.push(empty);
    }
    container.replaceChildren(...rows);
    container.scrollTop = oldScroll;
    syncFileActions();
}

async function loadFiles(view = fileView, passive = false) {
    const serial = ++fileQueries[view];
    if (view === "sd" && !printerReady()) return;
    if (view === "esp" && (!state?.esp_sd_available || state.active)) return;
    try {
        const {files} = await request(fileListEndpoints[view]);
        if (serial !== fileQueries[view]) return;
        if (view === "server") files.sort((a, b) => b.date - a.date || a.path.localeCompare(b.path));
        if (!passive || JSON.stringify(files) !== JSON.stringify(libraries[view])) {
            libraries[view] = files;
            if (view === "sd") sdLoaded = true;
            if (view === "esp") espLoaded = true;
            if (view !== "server" && !storageSelection(view)) selectedStorage[view] = null;
            if (view === fileView) renderFiles();
        }
        if (view === "esp" && view === fileView) readEspEstimates(files);
    } catch (error) {
        if (serial === fileQueries[view] && !passive && view === fileView) {
            if (view !== "server") {
                if (view === "esp") {
                    libraries.esp = [];
                    selectedStorage.esp = null;
                    espLoaded = false;
                    syncFileActions();
                }
                const message = document.createElement("p");
                message.className = "files-empty";
                message.textContent = error.message;
                el("file-list").replaceChildren(message);
            } else fileFeedback(error.message, true);
        }
    }
}

async function readEspEstimates(files) {
    if (readingEspEstimates) return;
    readingEspEstimates = true;
    try {
        for (const file of files) {
            if (fileView !== "esp" || !printerReady()) break;
            if (!file.size || file.estimated_print_time !== undefined) continue;
            const result = await request("/api/esp-sd/estimate/" + encodeURIComponent(file.name));
            const entry = libraries.esp.find(candidate => candidate.name === file.name && candidate.size === file.size);
            if (entry && entry.estimated_print_time === undefined) {
                entry.estimated_print_time = result.estimated_print_time;
                if (fileView === "esp") renderFiles();
            }
        }
    } catch {
        // An ESP32 storage operation or a card removal can interrupt estimates. Refresh will retry.
    } finally {
        readingEspEstimates = false;
    }
}

function setFileView(view) {
    if (view === "esp" && !state?.esp_sd_available) return;
    fileView = view;
    el("file-search").value = "";
    fileFeedback("");
    renderFiles();
    if (view !== "server" || !libraries.server.length) loadFiles(view);
}

function chooseFile(file) {
    if (!file || fileOperation) return;
    setFileView("server");
    if (!/\.(?:gcode|gco|g)$/i.test(file.name) || file.size === 0) {
        fileFeedback("Choose a nonempty .gcode, .gco, or .g file.", true);
        return;
    }
    pendingFile = file;
    fileFeedback("");
    renderFiles();
}

async function sendSelected(mode) {
    let file = selection();
    if (!file || fileOperation || (mode !== "save" && !printerReady())) return;
    if (mode === "esp" && !state?.esp_sd_available) return;
    if (mode === "live" && !confirm("Start a buffered print of " + file.name + "? Clear the build plate first.")) return;
    if (mode === "esp" && !confirm("Copy " + file.name + " to the ESP32 card and start printing? Clear the build plate first.")) return;
    fileOperation = true;
    syncControls();
    try {
        if (pendingFile) {
            fileFeedback("Uploading " + pendingFile.name + " to the server…");
            const form = new FormData();
            form.append("file", pendingFile);
            const saved = await request("/api/files/local", form);
            file = saved.files.local;
            selectedPath = file.path;
            pendingFile = null;
            await loadFiles("server");
        }
        if (mode === "save") {
            fileFeedback("Saved to the server.");
        } else {
            await request(fileEndpoints[mode], {path: file.path});
            fileFeedback(mode === "sd" ? "Binary upload started. See Job status for progress." :
                mode === "esp" ? "Sending the file to the ESP32 card. See Job status for progress." : "Buffered live print started.");
        }
    } catch (error) {
        fileFeedback(error.message, true);
    } finally {
        await refresh();
        fileOperation = false;
        syncControls();
    }
}

async function uploadSelectedToEsp() {
    const file = selection();
    if (!file?.size || !state?.esp_sd_available || !printerReady()) return;
    fileOperation = true;
    syncControls();
    fileFeedback("Uploading " + file.name + " to ESP32 Storage…");
    try {
        let data = {path: file.path};
        if (pendingFile) {
            data = new FormData();
            data.append("file", pendingFile);
        }
        const {name} = await request("/api/esp-sd/upload", data);
        pendingFile = null;
        fileFeedback("Saved " + name + " to ESP32 Storage for later printing.");
        await loadFiles("esp", true);
    } catch (error) {
        fileFeedback(error.message, true);
    } finally {
        await refresh();
        fileOperation = false;
        syncControls();
    }
}

function switchPage() {
    const name = location.hash.slice(1);
    const active = ["eeprom", "mesh", "settings", "timelapse"].includes(name) ? name : "dashboard";
    for (const page of document.querySelectorAll(".page")) page.hidden = page.id !== active;
    for (const tab of document.querySelectorAll("nav a")) {
        if (tab.hash === "#" + active) tab.setAttribute("aria-current", "page");
        else tab.removeAttribute("aria-current");
    }
    if (active === "dashboard") renderTerminal();
    if (typeof syncCamera === "function") syncCamera();
    if (typeof syncPreferences === "function") syncPreferences();
    if (["files", "controls", "terminal"].includes(name)) el(name).scrollIntoView({block: "nearest"});
}

el("login-form").addEventListener("submit", async event => {
    event.preventDefault();
    try {
        await request("/api/login", {key: event.target.elements.key.value});
        event.target.reset();
        el("login-error").textContent = "";
        el("login-panel").hidden = true;
        needsLogin = false;
        refresh();
    } catch (error) {
        el("login-error").textContent = error.message;
    }
});
el("connect").addEventListener("click", () => printerAction(() => request(state?.connected ? "/api/disconnect" : "/api/connect", {})));
for (const action of ["pause", "color", "start"]) {
    el(action + "-job").addEventListener("click", () => printerAction(() =>
        request("/api/job/control", {action, prompt: state?.job?.interaction?.prompt})));
}
el("cancel").addEventListener("click", () => {
    const job = state?.job?.mode === "esp_copy" ? "transfer" : "print";
    if (confirm("Cancel the current " + job + "?")) printerAction(() => request("/api/cancel", {}));
});
el("browse-file").addEventListener("click", () => el("upload-file").click());
el("upload-file").addEventListener("change", event => {
    chooseFile(event.target.files[0]);
    event.target.value = "";
});
el("drop-zone").addEventListener("dragover", event => {
    event.preventDefault();
    el("drop-zone").classList.add("dragging");
});
el("drop-zone").addEventListener("dragleave", event => {
    if (!el("drop-zone").contains(event.relatedTarget)) el("drop-zone").classList.remove("dragging");
});
el("drop-zone").addEventListener("drop", event => {
    event.preventDefault();
    el("drop-zone").classList.remove("dragging");
    const dropped = event.dataTransfer.files;
    if (dropped.length === 1) chooseFile(dropped[0]);
    else if (dropped.length > 1) fileFeedback("Drop one G-code file at a time.", true);
});
el("view-server").addEventListener("click", () => setFileView("server"));
el("view-sd").addEventListener("click", () => setFileView("sd"));
el("view-esp").addEventListener("click", () => setFileView("esp"));
el("file-search").addEventListener("input", renderFiles);
el("refresh-files").addEventListener("click", () => loadFiles());
el("clear-file").addEventListener("click", () => {
    pendingFile = null;
    fileFeedback("");
    renderFiles();
});
el("save-file").addEventListener("click", () => sendSelected("save"));
el("binary-file").addEventListener("click", () => sendSelected("sd"));
el("live-file").addEventListener("click", () => sendSelected("live"));
el("esp-sd-file").addEventListener("click", () => sendSelected("esp"));
el("upload-esp-file").addEventListener("click", uploadSelectedToEsp);
el("print-sd-file").addEventListener("click", () => {
    const file = storageSelection("sd");
    if (file && printerReady() && confirm("Print " + file.name + " from the printer SD card? Clear the build plate first.")) {
        printerAction(async () => {
            await request("/api/sd/print", {path: file.name});
            fileFeedback("Printing from the SD card. See Job status for progress.");
        });
    }
});
for (const action of ["print", "copy"]) {
    el(action + "-esp-file").addEventListener("click", () => {
        const file = storageSelection("esp");
        if (!file?.size || !state?.esp_sd_available || !printerReady()) return;
        const print = action === "print";
        const prompt = print ? "Print " + file.name + " from the ESP32 card? Clear the build plate first." :
            "Copy " + file.name + " to the printer SD card for later printing? Put the TFT in Marlin Mode.";
        if (!confirm(prompt)) return;
        printerAction(async () => {
            await request("/api/esp-sd/stored/" + action, {name: file.name});
            fileFeedback(print ? "ESP32 card print started. See Job status." :
                "Copy to printer SD started. See Job status.");
        });
    });
}
el("delete-file").addEventListener("click", async () => {
    const view = fileView;
    const server = view === "server";
    const file = server ? selection() : storageSelection(view);
    if (!file || fileOperation || (server ? !file.refs : !printerReady())) return;
    const target = {server: "the server", sd: "the printer SD card", esp: "ESP32 Storage"}[view];
    if (!confirm("Delete " + file.name + " from " + target + "?")) return;
    fileOperation = true;
    syncControls();
    try {
        if (server) {
            await request(file.refs.resource, undefined, "DELETE");
            selectedPath = null;
        } else {
            if (view === "esp") await request("/api/esp-sd/stored/delete", {name: file.name});
            else await request("/api/sd/delete", {path: file.name});
            selectedStorage[view] = null;
        }
        fileFeedback("File deleted from " + target + ".");
    } catch (error) {
        fileFeedback(error.message, true);
    } finally {
        fileOperation = false;
        await loadFiles();
        syncControls();
    }
});
el("terminal-form").addEventListener("submit", event => {
    event.preventDefault();
    const line = event.target.elements.line;
    printerAction(async () => {
        await request("/api/command", {line: line.value});
        line.value = "";
    });
});
for (const button of document.querySelectorAll("[data-gcode]")) {
    button.addEventListener("click", () => printerAction(
        () => request("/api/command", {line: button.dataset.gcode}), "Marlin acknowledged the command."));
}
for (const button of document.querySelectorAll("[data-jog]")) {
    button.addEventListener("click", () => {
        const [axis, sign] = button.dataset.jog;
        const step = Number(document.querySelector('input[name="jog-step"]:checked').value);
        printerAction(() => request("/api/jog", {axis, distance: sign === "-" ? -step : step}));
    });
}
for (const button of document.querySelectorAll("[data-extrude]")) {
    button.addEventListener("click", () => {
        const distance = Number(el("extruder-step").value) * Number(button.dataset.extrude);
        printerAction(() => request("/api/extrude", {distance}), "Marlin acknowledged the extrusion command.");
    });
}
for (const button of document.querySelectorAll("[data-filament]")) {
    button.addEventListener("click", () => {
        const field = el("filament-distance");
        if (!field.reportValidity()) return;
        const action = button.dataset.filament;
        const distance = field.value === "" ? null : field.valueAsNumber;
        const load = action === "load";
        if (!confirm(load ? "Insert the filament into the extruder and make sure the nozzle has room to purge. After loading, choose Continue on the printer screen."
                          : "Make sure the nozzle has room to purge. Unload the filament?")) return;
        printerAction(async () => {
            el("filament-status").textContent = load ? "Choose Continue on the printer screen after purging." : "Unloading filament…";
            await request("/api/filament", {action, distance});
        }, load ? "Filament load finished." : "Filament unload finished. Remove the filament if needed.");
    });
}
for (const button of document.querySelectorAll("[data-babystep]")) {
    button.addEventListener("click", () => {
        const distance = Number(el("babystep-size").value) * Number(button.dataset.babystep);
        printerAction(() => request("/api/babystep", {distance}), "Marlin acknowledged the Z babystep.");
    });
}
for (const form of document.querySelectorAll("[data-set]")) {
    form.addEventListener("submit", event => {
        event.preventDefault();
        const kind = {M104:"H", M140:"B", M106:"F"}[form.dataset.set];
        const value = form.elements.target.valueAsNumber;
        printerAction(() => request("/api/climate", {kind, value}), "Marlin acknowledged the setting.");
    });
}
el("cooldown").addEventListener("click", () => {
    if (state?.active && !confirm("Turn off both heaters and the part fan during this print?")) return;
    printerAction(() => request("/api/cooldown", {}));
});
el("poll-lines").addEventListener("change", renderTerminal);
window.addEventListener("hashchange", switchPage);
switchPage();
renderFiles();
refresh();
setInterval(refresh, 1500);
setInterval(() => {
    if (!state || needsLogin || fileOperation || el("dashboard").hidden) return;
    if (fileView === "server" || (fileView === "esp" && printerReady())) loadFiles(fileView, true);
}, 12000);
