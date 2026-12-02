const settingGroups = [
    ["Motion & geometry", [
        ["steps", "Steps per millimeter", "M92"],
        ["max_speed", "Maximum feedrate (mm/s)", "M203"],
        ["acceleration", "Axis acceleration limits (mm/s²)", "M201"],
        ["motion_acceleration", "Move acceleration (mm/s²)", "M204", {P: "Print", R: "Retract", T: "Travel"}],
        ["advanced_motion", "Jerk & minimum speeds", "M205", {
            B: "Minimum segment (µs)", S: "Minimum print (mm/s)", T: "Minimum travel (mm/s)",
            X: "X jerk", Y: "Y jerk", Z: "Z jerk", E: "E jerk", J: "Junction deviation (mm)"
        }],
        ["home_offset", "Home offsets (mm)", "M206"],
        ["z_offset", "Probe offsets (mm)", "M851"],
        ["leveling_fade", "Bed leveling fade", "M420", {Z: "Fade height (mm)"}],
        ["probe_speed", "BLTouch mode", "M401", {S: "High-speed mode"}, "S"],
        ["alignment_1", "Z alignment point 1 (mm)", "M422 S1"],
        ["alignment_2", "Z alignment point 2 (mm)", "M422 S2"]
    ]],
    ["Drivers & compensation", [
        ["currents", "Driver current (mA)", "M906", {X: "X", Y: "Y", Z: "Z1", E: "E0"}],
        ["current_secondary", "Secondary driver current (mA)", "M906 I1", {X: "X2", Y: "Y2", Z: "Z2"}],
        ["sensitivity", "Sensorless sensitivity", "M914"],
        ["fixed_motion", "Fixed-Time Motion", "M493", {S: "Enabled", H: "Axis synchronization", D: "Dynamic frequency mode"}, "SH"],
        ...["x", "y", "e"].map(axis => ["shaping_" + axis, axis.toUpperCase() + " input shaping", "M493 " + axis.toUpperCase(),
            {C: "Shaper type", A: "Frequency (Hz)", I: "Damping ratio", Q: "Vibration tolerance", F: "Frequency scaling"}]),
        ["linear_advance", "Linear Advance", "M900", {K: "K-factor"}]
    ]],
    ["Temperature", [
        ["preheat_pla", "PLA preheat preset", "M145 S0", {H: "Hotend (°C)", B: "Bed (°C)", F: "Fan (0–255)"}],
        ["preheat_petg", "PETG preheat preset", "M145 S1", {H: "Hotend (°C)", B: "Bed (°C)", F: "Fan (0–255)"}],
        ["bed_pid", "Bed PID", "M304", {P: "Proportional", I: "Integral", D: "Derivative"}],
        ["hotend_mpc", "Hotend model (MPC)", "M306 E0", {
            P: "Heater power (W)", C: "Block heat capacity", R: "Sensor responsiveness",
            A: "Ambient heat transfer", F: "Full-fan heat transfer", H: "Filament heat capacity"
        }],
        ["idle_timeout", "Heater idle timeout", "M86", {S: "Timeout (s)", T: "Trigger (°C)", B: "Bed after timeout (°C)", E: "Hotend after timeout (°C)"}]
    ]],
    ["Filament", [
        ["filament_moves", "Filament change distances", "M603", {L: "Load (mm)", U: "Unload (mm)"}],
        ["filament_runout", "Filament runout", "M412", {S: "Sensor enabled", D: "Runout distance (mm)"}, "S"],
        ["volumetric", "Volumetric extrusion", "M200", {S: "Enabled", D: "Filament diameter (mm)"}, "S"]
    ]]
];

let eepromReadAttempted = false;
let eepromHasValues = false;
let meshReadAttempted = false;
let meshOriginal = null;
let meshDraft = null;
let meshEditable = false;
let meshSelected = null;

function eepromChanges() {
    const changes = {};
    for (const field of el("eeprom-fields").querySelectorAll("[name]")) {
        const [group, axis] = field.name.split(".");
        const changed = field.value !== field.dataset.original;
        field.toggleAttribute("data-edited", changed);
        if (changed) (changes[group] ||= {})[axis] = Number(field.value);
    }
    return changes;
}

function filterSettings() {
    const query = el("eeprom-search").value.trim().toLowerCase();
    const holders = el("eeprom-fields").querySelectorAll(".setting-category");
    let visible = 0;
    for (const holder of holders) {
        let count = 0;
        let card = holder.nextElementSibling;
        while (card?.classList.contains("eeprom-group")) {
            card.hidden = !card.dataset.search.includes(query);
            count += Number(!card.hidden);
            card = card.nextElementSibling;
        }
        holder.hidden = !count;
        visible += count;
    }
    if (eepromHasValues && !visible) el("eeprom-status").textContent = "No settings match that search.";
    else if (eepromHasValues) el("eeprom-status").textContent = visible + " groups · Apply edits to Marlin, then save to EEPROM to keep them.";
}

function renderEeprom(values) {
    const root = el("eeprom-fields");
    root.replaceChildren();
    for (const [category, groups] of settingGroups) {
        const shown = groups.filter(([name]) => values[name]);
        if (!shown.length) continue;
        const heading = document.createElement("h2");
        heading.className = "setting-category";
        heading.textContent = category;
        root.append(heading);
        for (const [group, title, code, labels = {}, switches = ""] of shown) {
            const card = document.createElement("section");
            card.className = "panel eeprom-group";
            const header = document.createElement("div");
            header.className = "section-heading";
            const h3 = document.createElement("h3");
            h3.textContent = title;
            const docs = document.createElement("a");
            docs.href = "https://marlinfw.org/docs/gcode/" + code.split(" ")[0] + ".html";
            docs.target = "_blank";
            docs.rel = "noopener noreferrer";
            docs.textContent = code;
            docs.setAttribute("aria-label", "Marlin documentation for " + code);
            header.append(h3, docs);
            const fields = document.createElement("div");
            fields.className = "setting-fields";
            for (const [axis, value] of Object.entries(values[group])) {
                const label = document.createElement("label");
                label.textContent = labels[axis] || axis;
                const boolean = switches.includes(axis);
                const field = document.createElement(boolean ? "select" : "input");
                if (boolean) {
                    field.add(new Option("Off", "0"));
                    field.add(new Option("On", "1"));
                } else {
                    field.type = "number";
                    field.step = "any";
                    field.required = true;
                }
                field.name = group + "." + axis;
                field.value = value;
                field.dataset.original = String(value);
                label.append(field);
                fields.append(label);
            }
            card.dataset.search = (category + " " + title + " " + code + " " + fields.textContent).toLowerCase();
            card.append(header, fields);
            root.append(card);
        }
    }
    eepromHasValues = Boolean(root.childElementCount);
    filterSettings();
}

function meshChanged() {
    return Boolean(meshDraft?.some((row, y) => row.some((value, x) => value !== meshOriginal[y][x])));
}

function refreshSettingsButtons(ready) {
    const eepromDirty = Object.keys(eepromChanges()).length > 0;
    el("apply-eeprom").disabled = !ready || !eepromDirty;
    el("save-eeprom").disabled = !ready || !eepromHasValues || eepromDirty;
    for (const field of el("eeprom-fields").querySelectorAll("[name]")) field.disabled = !ready;
    const meshDirty = meshChanged();
    const canEdit = ready && meshEditable && Boolean(meshSelected);
    el("mesh-z").disabled = !canEdit;
    const validPoint = el("mesh-z").checkValidity();
    el("mesh-apply").disabled = !canEdit || !meshDirty || !validPoint;
    el("mesh-save").disabled = !canEdit || meshDirty || !validPoint;
    el("mesh-reset").disabled = !meshEditable || (!meshDirty && validPoint);
}

function syncSettings(ready) {
    refreshSettingsButtons(ready);
    const target = state?.z_alignment_target;
    el("z-align-target").textContent = Number.isFinite(target) ? target + " mm" : "—";
    if (!ready) return;
    if (location.hash === "#mesh" && !meshReadAttempted) {
        meshReadAttempted = true;
        queueMicrotask(() => printerAction(readMesh));
    }
    if (location.hash === "#eeprom" && !eepromReadAttempted) {
        eepromReadAttempted = true;
        queueMicrotask(() => printerAction(readEeprom));
    }
}

async function readEeprom() {
    eepromReadAttempted = true;
    renderEeprom(await request("/api/eeprom"));
}

function meshBounds() {
    const values = meshDraft.flat();
    return [Math.min(...values), Math.max(...values)];
}

function meshColor(value, min, max) {
    const span = max - min;
    const ratio = span ? (value - min) / span : .5;
    const [from, to, fraction] = ratio < .5 ? [[37, 71, 120], [37, 117, 112], ratio * 2] :
        [[37, 117, 112], [171, 97, 55], (ratio - .5) * 2];
    return "rgb(" + from.map((channel, i) => Math.round(channel + (to[i] - channel) * fraction)).join(",") + ")";
}

function drawMesh() {
    if (!meshDraft || el("mesh").hidden) return;
    const canvas = el("mesh-surface");
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    if (!width || !height) return;
    const scale = Math.min(devicePixelRatio || 1, 2);
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
    const ctx = canvas.getContext("2d");
    ctx.scale(scale, scale);
    const [min, max] = meshBounds();
    const center = (min + max) / 2;
    const range = Math.max(max - min, .04);
    const cols = meshDraft[0].length;
    const rows = meshDraft.length;
    const plane = (x, y, z = center) => {
        const u = x / Math.max(1, cols - 1);
        const v = y / Math.max(1, rows - 1);
        return [
            width * (.14 + .64 * u + .15 * v),
            height * (.64 + .17 * u - .39 * v - .31 * (z - center) / range)
        ];
    };
    const path = points => {
        ctx.beginPath();
        ctx.moveTo(...points[0]);
        for (const point of points.slice(1)) ctx.lineTo(...point);
    };
    const corners = [plane(0, 0), plane(cols - 1, 0), plane(cols - 1, rows - 1), plane(0, rows - 1)];
    path(corners);
    ctx.closePath();
    ctx.setLineDash([5, 5]);
    ctx.strokeStyle = "#577185";
    ctx.stroke();
    ctx.setLineDash([]);
    const point = (x, y) => plane(x, y, meshDraft[y][x]);
    for (let y = rows - 2; y >= 0; y--) {
        for (let x = cols - 2; x >= 0; x--) {
            const z = (meshDraft[y][x] + meshDraft[y][x + 1] + meshDraft[y + 1][x + 1] + meshDraft[y + 1][x]) / 4;
            path([point(x, y), point(x + 1, y), point(x + 1, y + 1), point(x, y + 1)]);
            ctx.closePath();
            ctx.fillStyle = meshColor(z, min, max);
            ctx.fill();
            ctx.strokeStyle = "#8db0c4";
            ctx.lineWidth = 1;
            ctx.stroke();
        }
    }
    for (const [y, row] of meshDraft.entries()) {
        for (const x of row.keys()) {
            const active = meshSelected?.x === x && meshSelected?.y === y;
            ctx.beginPath();
            ctx.arc(...point(x, y), active ? 5.5 : 2.1, 0, 2 * Math.PI);
            ctx.fillStyle = active ? "#fcf2cd" : "#c8e3f4";
            ctx.fill();
            if (active) {
                ctx.strokeStyle = "#1b272f";
                ctx.lineWidth = 1.5;
                ctx.stroke();
            }
        }
    }
    ctx.fillStyle = "#a4b3c7";
    ctx.font = "12px Segoe UI, sans-serif";
    ctx.fillText("X+", width * .8, height * .89);
    ctx.fillText("Y+", width * .07, height * .32);
    ctx.fillText("Front", width * .11, height * .89);
}

function renderMeshPoints() {
    const [min, max] = meshBounds();
    for (const cell of el("mesh-grid").children) {
        const x = Number(cell.dataset.x);
        const y = Number(cell.dataset.y);
        const value = meshDraft[y][x];
        const edited = value !== meshOriginal[y][x];
        cell.textContent = value.toFixed(3);
        cell.setAttribute("aria-pressed", String(meshSelected?.x === x && meshSelected?.y === y));
        cell.setAttribute("aria-label", "X index " + x + ", Y index " + y + ", " + value.toFixed(5) + " millimeters");
        cell.classList.toggle("edited", edited);
        cell.style.setProperty("--mesh-color", meshColor(value, min, max));
    }
    const mm = value => value.toFixed(3) + " mm";
    el("mesh-metrics").replaceChildren(metric("Lowest", mm(min)), metric("Highest", mm(max)), metric("Range", mm(max - min)));
    drawMesh();
}

function selectMeshPoint(x, y) {
    meshSelected = {x, y};
    el("mesh-selected").textContent = "X index " + x + " · Y index " + y;
    el("mesh-original").textContent = "Printer value " + meshOriginal[y][x].toFixed(5) + " mm";
    el("mesh-z").value = meshDraft[y][x].toFixed(5);
    renderMeshPoints();
    refreshSettingsButtons(printerReady());
}

function showMesh(data, message) {
    const mesh = data.mesh;
    meshOriginal = mesh;
    meshDraft = mesh.map(row => [...row]);
    meshEditable = data.editable === true;
    const grid = el("mesh-grid");
    grid.replaceChildren();
    grid.style.gridTemplateColumns = "repeat(" + mesh[0].length + ", minmax(0,1fr))";
    for (let y = mesh.length - 1; y >= 0; y--) {
        for (let x = 0; x < mesh[y].length; x++) {
            const cell = document.createElement("button");
            cell.type = "button";
            cell.className = "mesh-cell";
            cell.dataset.x = x;
            cell.dataset.y = y;
            cell.addEventListener("click", () => selectMeshPoint(x, y));
            grid.append(cell);
        }
    }
    el("mesh-layout").hidden = false;
    el("mesh-range").textContent = mesh[0].length + " × " + mesh.length + " points";
    el("mesh-status").textContent = message || (meshEditable ? "Select a point to edit its height." :
        "Marlin returned a display mesh. A reported bilinear grid is needed to edit points.");
    selectMeshPoint(meshSelected && meshSelected.x < mesh[0].length ? meshSelected.x : Math.floor(mesh[0].length / 2),
        meshSelected && meshSelected.y < mesh.length ? meshSelected.y : Math.floor(mesh.length / 2));
}

async function readMesh() {
    meshReadAttempted = true;
    showMesh(await request("/api/mesh"));
}

function discardMeshDraft() {
    return !meshChanged() || confirm("Discard the unapplied mesh edits?");
}

el("eeprom-search").addEventListener("input", filterSettings);
el("eeprom-form").addEventListener("input", () => refreshSettingsButtons(printerReady()));
el("eeprom-form").addEventListener("submit", event => {
    event.preventDefault();
    if (!event.target.reportValidity()) return;
    const updates = eepromChanges();
    if (Object.keys(updates).length) {
        printerAction(async () => {
            renderEeprom(await request("/api/eeprom", updates));
            el("eeprom-status").textContent = "Edits applied. Review Marlin’s readback and save to keep them.";
        });
    }
});
document.querySelector('[data-query="eeprom"]').addEventListener("click", () => {
    if (!Object.keys(eepromChanges()).length || confirm("Discard the unapplied settings edits?")) printerAction(readEeprom);
});
el("save-eeprom").addEventListener("click", () => printerAction(async () => {
    const result = await request("/api/command", {line: "M500"});
    if (!result.lines.some(line => line.includes("Settings Stored"))) throw new Error("Marlin did not confirm saving settings.");
    el("eeprom-status").textContent = "Marlin saved the settings to EEPROM.";
}));
el("reload-eeprom").addEventListener("click", () => {
    if (!confirm("Reload the settings and mesh stored in EEPROM? This replaces the current values in Marlin.")) return;
    printerAction(async () => {
        await request("/api/command", {line: "M501"});
        meshOriginal = meshDraft = meshSelected = null;
        meshEditable = meshReadAttempted = false;
        el("mesh-layout").hidden = true;
        el("mesh-status").textContent = "Read the reloaded mesh from Marlin.";
        await readEeprom();
        el("eeprom-status").textContent = "Reloaded the saved settings.";
    });
});
document.querySelector('[data-query="mesh"]').addEventListener("click", () => {
    if (discardMeshDraft()) printerAction(readMesh);
});
el("probe").addEventListener("click", () => {
    if (discardMeshDraft() && confirm("Home and probe the clear build plate? Marlin may preheat for leveling.")) {
        printerAction(async () => showMesh(await request("/api/mesh/probe", {}), "New mesh read. Save it to keep it in EEPROM."));
    }
});
el("z-align").addEventListener("click", () => {
    if (!confirm("Align the Z motors now? This moves the nozzle and probes the bed. Make sure the build plate is clear.")) return;
    printerAction(async () => {
        const status = el("z-align-result");
        status.textContent = "Aligning Z motors…";
        showPosition();
        try {
            const result = await request("/api/mesh/align", {});
            status.textContent = "Measured difference " + result.measured.toFixed(3) + " mm. " +
                (result.target_reached ? "Target reached. Probe the bed for a fresh mesh." : "Iteration limit reached before hitting the target.");
        } catch (error) {
            status.textContent = "Z alignment did not finish successfully.";
            throw error;
        }
    });
});
el("mesh-z").addEventListener("input", event => {
    const field = event.target;
    if (meshSelected && field.checkValidity()) {
        meshDraft[meshSelected.y][meshSelected.x] = Number(field.valueAsNumber.toFixed(5));
        renderMeshPoints();
    }
    refreshSettingsButtons(printerReady());
});
el("mesh-reset").addEventListener("click", () => {
    meshDraft = meshOriginal.map(row => [...row]);
    selectMeshPoint(meshSelected.x, meshSelected.y);
    el("mesh-status").textContent = "Restored the last mesh read from Marlin.";
});
el("mesh-apply").addEventListener("click", () => printerAction(async () => {
    const data = await request("/api/mesh", {original: meshOriginal, mesh: meshDraft});
    showMesh(data, "Edits applied to Marlin. Save to EEPROM to keep them.");
}));
el("mesh-save").addEventListener("click", () => printerAction(async () => {
    await request("/api/mesh/save", {mesh: meshOriginal});
    el("mesh-status").textContent = "Mesh and current Marlin settings saved to EEPROM.";
}));
new ResizeObserver(drawMesh).observe(el("mesh-surface"));
window.addEventListener("hashchange", () => syncSettings(printerReady()));
syncSettings(printerReady());
