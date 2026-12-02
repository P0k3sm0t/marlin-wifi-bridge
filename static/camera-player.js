const cameraCodec = 'video/mp4; codecs="avc1.42C01F"';

function cameraEvent(target, event, signal, start) {
    return new Promise((resolve, reject) => {
        const clear = () => {
            target.removeEventListener(event, done);
            target.removeEventListener("error", failed);
            signal.removeEventListener("abort", failed);
        };
        const done = () => { clear(); resolve(); };
        const failed = () => { clear(); reject(new Error("Camera video ended")); };
        if (signal.aborted) return failed();
        target.addEventListener(event, done, {once: true});
        target.addEventListener("error", failed, {once: true});
        signal.addEventListener("abort", failed, {once: true});
        try { start(); } catch (error) { clear(); reject(error); }
    });
}

async function* cameraSegments(body) {
    const reader = body.getReader();
    let pending = new Uint8Array();
    try {
        for (;;) {
            const {value, done} = await reader.read();
            if (done) return;
            const joined = new Uint8Array(pending.length + value.length);
            joined.set(pending);
            joined.set(value, pending.length);
            const sizes = new DataView(joined.buffer);
            let position = 0;
            while (position + 4 <= joined.length) {
                const size = sizes.getUint32(position);
                if (size < 8 || size > 4 * 1024 * 1024) throw new Error("Invalid camera video segment");
                if (position + 4 + size > joined.length) break;
                yield joined.subarray(position + 4, position + 4 + size);
                position += 4 + size;
            }
            pending = joined.subarray(position);
        }
    } finally {
        reader.releaseLock();
    }
}

function playCameraVideo(video, ready, fallback) {
    if (!window.MediaSource?.isTypeSupported(cameraCodec)) return null;
    const source = new MediaSource();
    const controller = new AbortController();
    const signal = controller.signal;
    const url = URL.createObjectURL(source);
    let started = false;
    const startup = setTimeout(failed, 8000);
    const stop = () => {
        if (signal.aborted) return;
        controller.abort();
        clearTimeout(startup);
        video.removeEventListener("playing", playing);
        video.removeEventListener("error", failed);
        video.pause();
        video.removeAttribute("src");
        video.load();
        URL.revokeObjectURL(url);
    };
    function failed() {
        if (signal.aborted) return;
        stop();
        fallback();
    }
    function playing() {
        clearTimeout(startup);
        ready();
    }
    video.addEventListener("playing", playing);
    video.addEventListener("error", failed);

    (async () => {
        await cameraEvent(source, "sourceopen", signal, () => { video.src = url; });
        const buffer = source.addSourceBuffer(cameraCodec);
        const response = await fetch("/api/camera/stream/video", {signal});
        if (!response.ok || !response.body) throw new Error("H.264 camera stream is unavailable");
        for await (const data of cameraSegments(response.body)) {
            await cameraEvent(buffer, "updateend", signal, () => buffer.appendBuffer(data));
            const times = buffer.buffered;
            if (!times.length) continue;
            const start = times.start(times.length - 1);
            const edge = times.end(times.length - 1);
            const behind = edge - video.currentTime;
            const readyForPlayback = !started && edge - start >= .32;
            const farFromLive = started && (behind > .8 || video.currentTime < start - .04);
            if (readyForPlayback || farFromLive) {
                video.currentTime = Math.max(start, edge - .32);
            }
            if (readyForPlayback) {
                started = true;
                video.play().catch(failed);
            }
            video.playbackRate = started && behind > .43 && behind <= .8 ? 1.08 : 1;
            if (video.currentTime - times.start(0) > 5) {
                await cameraEvent(buffer, "updateend", signal, () => buffer.remove(0, video.currentTime - 2));
            }
        }
        failed();
    })().catch(failed);
    return stop;
}
