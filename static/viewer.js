const clip = new URLSearchParams(location.search).get("clip");
const live = clip === null;
const title = document.getElementById("viewer-title");
const statusText = document.getElementById("viewer-status");
const login = document.getElementById("viewer-login");
const retry = document.getElementById("viewer-retry");
const media = document.getElementById(live ? "viewer-camera" : "viewer-recording");
const liveVideo = document.getElementById("viewer-live-video");
let signInNeeded = false;
let stopLiveVideo = null;

title.textContent = live ? "Printer camera" : "Timelapse recording";
document.title = title.textContent + " · Marlin WiFi Bridge";

async function post(path, data = {}) {
    return fetch(path, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(data)
    });
}

function unavailable() {
    media.hidden = true;
    if (signInNeeded) {
        statusText.textContent = "Sign in to watch in this window.";
        login.hidden = false;
        return;
    }
    statusText.textContent = live ? "Could not connect to the camera." : "Could not play this recording.";
    retry.hidden = false;
}

async function startViewer() {
    stopLiveVideo?.();
    stopLiveVideo = null;
    liveVideo.hidden = true;
    media.hidden = true;
    login.hidden = retry.hidden = true;
    statusText.hidden = false;
    statusText.textContent = live ? "Connecting to the camera…" : "Loading recording…";
    signInNeeded = false;
    try {
        const response = await post(live ? "/api/camera/session" : "/api/timelapse/session");
        signInNeeded = response.status === 401;
        // The original window may already have established a media-only session.
        if (!response.ok && !signInNeeded) throw new Error("Media session failed");
        if (live) {
            const useImage = () => {
                liveVideo.hidden = true;
                stopLiveVideo = null;
                media.src = "/api/camera/stream?view=" + Date.now();
            };
            stopLiveVideo = playCameraVideo(liveVideo, () => {
                liveVideo.hidden = false;
                statusText.hidden = true;
            }, useImage);
            if (!stopLiveVideo) useImage();
        } else media.src = "/api/timelapse/video/" + clip;
    } catch {
        unavailable();
    }
}

media.addEventListener(live ? "load" : "loadedmetadata", () => {
    media.hidden = false;
    statusText.hidden = true;
});
media.addEventListener("error", unavailable);
retry.addEventListener("click", startViewer);
window.addEventListener("pagehide", () => stopLiveVideo?.());
login.addEventListener("submit", async event => {
    event.preventDefault();
    const button = login.querySelector("button");
    button.disabled = true;
    try {
        const result = await post("/api/login", {key: login.elements.key.value});
        if (!result.ok) throw new Error("Access key did not match.");
        login.reset();
        await startViewer();
    } catch (error) {
        statusText.textContent = error.message;
    } finally {
        button.disabled = false;
    }
});

if (live || /^[0-9a-f]{24}$/.test(clip)) startViewer();
else statusText.textContent = "That recording does not exist.";
