const timelapseForm = el("timelapse-form");
const serverForm = el("server-form");
const videoPlayer = el("timelapse-player");
const videoRoute = "/api/timelapse/video/";
let settingsVisible = false;
let timelapseVisible = false;
let libraryLoading = false;
let lastLibrary = "";
let clips = [];
let selectedClip = null;
let selectionPending = 0;

function preferenceRows(pairs) {
    return pairs.flatMap(([key, value]) => {
        const label = document.createElement("dt");
        const text = document.createElement("dd");
        label.textContent = key;
        text.textContent = value;
        return [label, text];
    });
}

async function loadPreferences() {
    for (const form of [timelapseForm, serverForm]) form.querySelector("button").disabled = true;
    try {
        const config = await request("/api/settings");
        timelapseForm.elements.timelapse.checked = config.timelapse;
        timelapseForm.elements.interval.value = config.interval;
        timelapseForm.elements.fps.value = config.fps;
        serverForm.elements.ack_seconds.value = config.ack_seconds;
        el("timelapse-settings-status").textContent = config.ffmpeg ? "" : "FFmpeg is unavailable on the server.";
        el("server-details").replaceChildren(...preferenceRows([
            ["Server address", config.server_url], ["Printer bridge", config.bridge], ["Data folder", config.data_directory],
            ["Access key", config.access_key_required ? "Required" : "Local access"], ["Upload limit", `${config.max_upload_mib} MiB`],
        ]));
        const bridge = new URL(config.bridge);
        el("esp-settings-link").href = `http://${bridge.hostname}/?maintenance=1`;
        for (const form of [timelapseForm, serverForm]) {
            form.querySelector("fieldset").disabled = false;
            form.querySelector("button").disabled = false;
        }
    } catch (error) {
        el("server-settings-status").textContent = error.message;
    }
}

function syncPreferences() {
    const settingsOpen = Boolean(state) && !el("settings").hidden;
    if (settingsOpen && !settingsVisible) loadPreferences();
    settingsVisible = settingsOpen;
    const timelapseOpen = Boolean(state) && !el("timelapse").hidden;
    if (timelapseOpen && !timelapseVisible) refreshRecordings();
    if (!timelapseOpen && timelapseVisible) {
        videoPlayer.pause();
        selectionPending++;
    }
    timelapseVisible = timelapseOpen;
}

async function savePreferences(form, status, changes) {
    const button = form.querySelector("button");
    button.disabled = true;
    status.textContent = "Saving…";
    try {
        await request("/api/settings", changes);
        status.textContent = "Settings saved.";
    } catch (error) {
        status.textContent = error.message;
    } finally {
        button.disabled = false;
    }
}

timelapseForm.addEventListener("submit", event => {
    event.preventDefault();
    const fields = timelapseForm.elements;
    savePreferences(timelapseForm, el("timelapse-settings-status"), {
        timelapse: fields.timelapse.checked, interval: fields.interval.valueAsNumber, fps: fields.fps.valueAsNumber,
    });
});
serverForm.addEventListener("submit", event => {
    event.preventDefault();
    savePreferences(serverForm, el("server-settings-status"), {ack_seconds: serverForm.elements.ack_seconds.valueAsNumber});
});

el("esp-settings-refresh").addEventListener("click", async event => {
    const button = event.currentTarget;
    const status = el("esp-settings-status");
    button.disabled = true;
    status.textContent = "Reading bridge settings…";
    try {
        const config = await request("/api/esp-settings");
        const groups = new Map();
        for (const field of config.settings) {
            if (!groups.has(field.group)) groups.set(field.group, []);
            groups.get(field.group).push([field.name.replaceAll("_", " "), field.value]);
        }
        el("esp-settings-details").replaceChildren(...Array.from(groups, ([name, fields]) => {
            const details = document.createElement("details");
            const label = document.createElement("summary");
            const values = document.createElement("dl");
            label.textContent = name.replaceAll("/", " · ").replaceAll("_", " ");
            values.className = "preferences-details";
            values.append(...preferenceRows(fields));
            details.append(label, values);
            return details;
        }));
        el("esp-settings-link").href = new URL("?maintenance=1", config.bridge_url);
        status.textContent = groups.size ? "Use ESP3D setup to change these values." : "The bridge did not report any settings.";
    } catch (error) {
        status.textContent = error.message;
    } finally {
        button.disabled = false;
    }
});

function renderRecordings() {
    const library = el("timelapse-library");
    library.replaceChildren(...clips.map(clip => {
        const row = document.createElement("button");
        row.type = "button";
        row.className = "recording-row";
        row.setAttribute("aria-pressed", String(clip.id === selectedClip?.id));
        const title = document.createElement("strong");
        const detail = document.createElement("small");
        title.textContent = clip.name;
        const date = new Date(clip.started).toLocaleString();
        const duration = Math.max(1, Math.round(clip.frames / clip.fps));
        const modes = {live: "Buffered live", sd_print: "Printer SD", esp_card: "ESP32 card"};
        detail.textContent = `${date} · ${modes[clip.mode] || "Print"} · ${duration} s · ${clip.outcome}`;
        row.append(title, detail);
        row.addEventListener("click", () => selectRecording(clip));
        return row;
    }));
}

function clearRecording() {
    selectedClip = null;
    videoPlayer.pause();
    videoPlayer.removeAttribute("src");
    videoPlayer.load();
    videoPlayer.hidden = true;
    el("timelapse-actions").hidden = true;
    el("timelapse-empty").hidden = false;
}

async function selectRecording(clip) {
    const sequence = ++selectionPending;
    const status = el("timelapse-action-status");
    status.textContent = "Loading preview…";
    try {
        await request("/api/timelapse/session", {});
        if (sequence !== selectionPending) return;
        selectedClip = clip;
        videoPlayer.src = videoRoute + clip.id;
        videoPlayer.hidden = false;
        el("timelapse-empty").hidden = true;
        el("timelapse-actions").hidden = false;
        el("timelapse-popout").href = "/viewer.html?clip=" + clip.id;
        const download = el("timelapse-download");
        download.href = videoPlayer.src;
        download.download = `${clip.name.replace(/\.[^.]+$/, "")}-timelapse.mp4`;
        status.textContent = "";
        renderRecordings();
    } catch (error) {
        if (sequence === selectionPending) status.textContent = error.message;
    }
}

async function refreshRecordings() {
    if (libraryLoading) return;
    libraryLoading = true;
    const status = el("timelapse-status");
    try {
        const data = await request("/api/timelapse");
        const description = data.recording ? `Recording ${data.recording.name} · ${data.recording.frames} frames` :
            data.rendering ? `Rendering ${data.rendering}…` : data.clips.length ? `${data.clips.length} saved` : "No recordings yet.";
        status.textContent = [description, data.warning].filter(Boolean).join(" · ");
        const signature = JSON.stringify(data.clips);
        if (signature !== lastLibrary) {
            lastLibrary = signature;
            clips = data.clips;
            if (selectedClip && !clips.some(clip => clip.id === selectedClip.id)) clearRecording();
            renderRecordings();
        }
    } catch (error) {
        status.textContent = error.message;
    } finally {
        libraryLoading = false;
    }
}

el("timelapse-refresh").addEventListener("click", refreshRecordings);
el("timelapse-popout").addEventListener("click", openViewer);
el("timelapse-delete").addEventListener("click", async event => {
    const clip = selectedClip;
    if (!clip || !confirm(`Delete the timelapse for ${clip.name}?`)) return;
    const button = event.currentTarget;
    button.disabled = true;
    try {
        if (selectedClip === clip) clearRecording();
        await request(videoRoute + clip.id, undefined, "DELETE");
        await refreshRecordings();
    } catch (error) {
        el("timelapse-action-status").textContent = error.message;
    } finally {
        button.disabled = false;
    }
});
videoPlayer.addEventListener("error", () => {
    if (selectedClip) el("timelapse-action-status").textContent = "Could not play this recording. Try reopening it.";
});
setInterval(() => { if (timelapseVisible && !document.hidden) refreshRecordings(); }, 3000);
syncPreferences();
