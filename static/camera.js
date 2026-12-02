const cameraForm = el("camera-form");
const cameraImage = el("camera-image");
const cameraVideo = el("camera-video");
let cameraSettingsOpen = false;
let cameraBusy = false;
let cameraPaused = false;
let cameraStarted = 0;
let cameraLastLive = 0;
let cameraRetryAfter = 0;
let stopCameraVideo = null;

function setCameraStatus(message) {
    el("camera-status").textContent = message;
    el("camera-placeholder").hidden = !message;
    cameraImage.hidden = Boolean(message) || Boolean(stopCameraVideo);
    cameraVideo.hidden = Boolean(message) || !stopCameraVideo;
}

function stopCamera() {
    cameraStarted = cameraLastLive = 0;
    stopCameraVideo?.();
    stopCameraVideo = null;
    cameraImage.removeAttribute("src");
    cameraVideo.hidden = true;
}

function retryCamera() {
    stopCamera();
    cameraRetryAfter = Date.now() + 4000;
    setCameraStatus("Camera unavailable. Retrying…");
}

function showCameraSettings(camera) {
    const fields = cameraForm.elements;
    fields.host.value = camera.host || "";
    fields.username.value = camera.username || "";
    fields.password.value = "";
    fields.password.required = !camera.configured;
    fields.password.placeholder = camera.configured ? "Leave blank to keep saved password" : "";
    fields.quality.value = camera.quality || "standard";
}

function syncCamera() {
    const camera = state?.camera;
    const settingsOpen = !el("settings").hidden && Boolean(camera);
    if (settingsOpen && !cameraSettingsOpen) {
        showCameraSettings(camera);
        el("camera-settings-status").textContent = camera.ready ? "" : "FFmpeg is unavailable on the server.";
    }
    cameraSettingsOpen = settingsOpen;
    el("camera-fields").disabled = !camera || cameraBusy;
    el("camera-save").disabled = !camera || cameraBusy;
    el("camera-test").disabled = !camera?.configured || !camera.ready || cameraBusy;

    const watchable = camera?.configured && camera.ready;
    el("camera-popout").hidden = !watchable;
    el("camera-toggle").hidden = !watchable;
    el("camera-toggle").textContent = cameraPaused ? "Resume feed" : "Pause feed";
    if (el("dashboard").hidden || document.hidden || !watchable || cameraPaused) {
        if (cameraStarted) stopCamera();
        setCameraStatus(!camera ? "Camera status unavailable." :
            !camera.configured ? "Add your Tapo camera in Settings." :
            !camera.ready ? "FFmpeg is unavailable on the server." : "Camera feed paused.");
        return;
    }
    const now = Date.now();
    if (cameraStarted && camera.live) cameraLastLive = now;
    if (cameraStarted && now - (cameraLastLive || cameraStarted) > 13000) {
        retryCamera();
    }
    if (!cameraStarted) {
        if (now < cameraRetryAfter) {
            setCameraStatus("Camera unavailable. Retrying…");
            return;
        }
        setCameraStatus("Connecting to the camera…");
        cameraStarted = now;
        // OrcaSlicer adds its access key to fetch requests, including this camera session request.
        request("/api/camera/session", {}).then(() => {
            if (cameraStarted !== now) return;
            const useImage = () => {
                stopCameraVideo = null;
                if (cameraStarted !== now) return;
                setCameraStatus("Connecting to the camera…");
                cameraImage.src = "/api/camera/stream?view=" + now;
            };
            stopCameraVideo = playCameraVideo(cameraVideo, () => setCameraStatus(""), useImage);
            if (!stopCameraVideo) useImage();
        }).catch(() => {
            if (cameraStarted === now) retryCamera();
        });
    }
    if (cameraImage.naturalWidth && cameraLastLive) setCameraStatus("");
}

async function cameraAction(work) {
    if (cameraBusy) return;
    cameraBusy = true;
    syncCamera();
    try {
        await work(el("camera-settings-status"));
    } catch (error) {
        el("camera-settings-status").textContent = error.message;
    } finally {
        cameraBusy = false;
        syncCamera();
    }
}

cameraForm.addEventListener("submit", event => {
    event.preventDefault();
    const fields = cameraForm.elements;
    const values = {host: fields.host.value.trim(), username: fields.username.value.trim(),
        password: fields.password.value, quality: fields.quality.value};
    cameraAction(async status => {
        status.textContent = "Saving camera settings…";
        const camera = await request("/api/camera", values);
        state.camera = camera;
        stopCamera();
        cameraRetryAfter = 0;
        showCameraSettings(camera);
        status.textContent = "Camera saved. Use Test connection to check the feed.";
    });
});
el("camera-test").addEventListener("click", () => cameraAction(async status => {
    status.textContent = "Waiting for video from the saved camera…";
    await request("/api/camera/test", {});
    status.textContent = "Video received. Open Workspace to view the feed.";
}));
el("camera-toggle").addEventListener("click", () => {
    cameraPaused = !cameraPaused;
    cameraRetryAfter = 0;
    syncCamera();
});
el("camera-popout").addEventListener("click", openViewer);
cameraImage.addEventListener("load", () => {
    if (cameraStarted && cameraImage.naturalWidth) setCameraStatus("");
});
cameraImage.addEventListener("error", () => {
    if (cameraStarted) retryCamera();
});
document.addEventListener("visibilitychange", syncCamera);
syncCamera();
