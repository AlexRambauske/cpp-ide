let editor;
let initialCode = "// Loading template...\n";
const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || "";
const nativeFetch = window.fetch.bind(window);
window.fetch = (url, options = {}) => {
  const method = (options.method || "GET").toUpperCase();
  if (method !== "GET" && method !== "HEAD" && method !== "OPTIONS") {
    let sameOrigin = true;
    try {
      sameOrigin = typeof url === "string"
        ? new URL(url, window.location.href).origin === window.location.origin
        : url.origin === window.location.origin;
    } catch (_) {
      sameOrigin = false;
    }
    if (sameOrigin) {
      const headers = new Headers(options.headers || {});
      headers.set("X-CSRF-Token", csrfToken);
      options = { ...options, headers };
    }
  }
  return nativeFetch(url, options).then(response => {
    if (response.status === 401) {
      document.getElementById("ide-container")?.classList.add("hidden");
      document.getElementById("auth-screen")?.classList.remove("hidden");
    }
    return response;
  });
};

const CF_ACTIONS = [
  { name: "Auto autosave", func: everythingSave },
  { name: "Codeforces single problem upsolve", func: codeforcesSingleSave },
  { name: "Codeforces contest", func: codeforcesContestSave },
  { name: "AtCoder contest", func: atcoderContestSave },
  { name: "AtCoder single problem upsolve", func: atcoderSingleSave },
];

// ----------- Initialize Monaco Editor -----------
document.addEventListener("DOMContentLoaded", () => {
  const templatePromise = fetch("/api/template")
    .then(response => response.ok ? response.json() : { code: "// Could not load template\n" })
    .then(result => {
      initialCode = typeof result.code === "string" ? result.code : "// Could not load template\n";
    })
    .catch(() => {
      initialCode = "// Could not load template\n";
    });

  templatePromise.finally(() => {
    require.config({ paths: { vs: "/static/vendor/monaco/vs" } });
    require(["vs/editor/editor.main"], function () {
      editor = monaco.editor.create(document.getElementById("editor-container"), {
        value: initialCode,
        language: "cpp",
        theme: "vs-dark",
        automaticLayout: true,
        fontSize: 14,
        minimap: { enabled: false },
        mouseWheelZoom: true
      });
    editor.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.Digit0, () => {
      editor.trigger("keyboard", "editor.action.fontZoomReset", {});
    });

    let lastTouchDistance = null;

    function getTouchDistance(e) {
      if (e.touches.length < 2) return null;
      const dx = e.touches[0].clientX - e.touches[1].clientX;
      const dy = e.touches[0].clientY - e.touches[1].clientY;
      return Math.sqrt(dx * dx + dy * dy);
    }

    document.getElementById("editor-container").addEventListener("touchmove", (e) => {
      const distance = getTouchDistance(e);
      if (!distance) return;

      if (lastTouchDistance) {
        const delta = distance - lastTouchDistance;
        if (Math.abs(delta) > 5) {
          let fontSize = editor.getOption(monaco.editor.EditorOption.fontSize);
          fontSize += delta > 0 ? 1 : -1;
          fontSize = Math.max(8, Math.min(40, fontSize));
          editor.updateOptions({ fontSize });
        }
      }
      lastTouchDistance = distance;
    }, { passive: true });

    document.getElementById("editor-container").addEventListener("touchend", () => {
      lastTouchDistance = null;
    });
    });
  });
});

// ----------- Button Event Listeners -----------
document.addEventListener("DOMContentLoaded", () => {
  document.getElementById("run-button").addEventListener("click", runCode);
  document.getElementById("save-button").addEventListener("click", saveCurrent);
  document.getElementById("load-button").addEventListener("click", openLoadMenu);
  document.getElementById("download-button").addEventListener("click", downloadCurrentCode);
  document.getElementById("logout-button")?.addEventListener("click", logout);
  document.getElementById("login-button")?.addEventListener("click", () => submitAuth("login"));
  document.getElementById("signup-button")?.addEventListener("click", () => submitAuth("signup"));
  document.getElementById("auth-card")?.addEventListener("submit", event => {
    event.preventDefault();
    submitAuth("login");
  });
  document.getElementById("close-save-menu")?.addEventListener("click", closeSaveMenu);
  document.getElementById("close-load-menu").addEventListener("click", () => {
    document.getElementById("load-menu").style.display = "none";
  });
  document.getElementById("cf-menu-button").addEventListener("click", () => {
    document.getElementById("cf-menu").style.display = "flex";
  });
  document.getElementById("close-cf-menu").addEventListener("click", () => {
    document.getElementById("cf-menu").style.display = "none";
  });

  const cfList = document.getElementById("cf-button-list");
  CF_ACTIONS.forEach(action => {
    const button = document.createElement("button");
    button.textContent = action.name;
    button.className = "codeforces-save";
    button.addEventListener("click", action.func);
    cfList.appendChild(button);
  });

  let warnOnLeave = true;
  window.addEventListener("beforeunload", event => {
    if (warnOnLeave) {
      event.preventDefault();
      event.returnValue = "";
    }
  });

  const sidePane = document.getElementById("side-pane");
  if (/Mobi|Android|iPhone|iPad|iPod/i.test(navigator.userAgent) && sidePane) {
    sidePane.classList.add("hidden");
  }
});

async function submitAuth(mode) {
  const errorBox = document.getElementById("auth-error");
  const username = document.getElementById("auth-username").value.trim();
  const password = document.getElementById("auth-password").value;
  errorBox.textContent = "";
  try {
    const response = await fetch(`/auth/${mode}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password })
    });
    const result = await response.json();
    if (!response.ok) {
      errorBox.textContent = result.message || "Authentication failed";
      return;
    }
    window.location.reload();
  } catch (_) {
    errorBox.textContent = "Unable to reach the server";
  }
}

async function logout() {
  try {
    await fetch("/auth/logout", { method: "POST" });
  } finally {
    window.location.reload();
  }
}

// ----------- 1) RUN CODE -----------
function runCode() {
  const code = editor.getValue();
  const input = document.getElementById("input").value;
  const outputBox = document.getElementById("output-box");
  const runtimeLabel = document.getElementById("runtime-label");
  const spinner = document.getElementById("spinner");

  // Show spinner
  spinner.style.display = "inline-block";

  fetch("/run", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ code, input }),
  })
    .then(res => res.json())
    .then(res => {
      outputBox.textContent = res.output || res.error || `Program exited with code ${res.exit_code}.`;
      outputBox.scrollTop = outputBox.scrollHeight;

      if (res.runtime !== undefined) {
        const compileTime = res.compile_time === undefined
          ? ""
          : `Compile time: ${res.compile_time.toFixed(4)} s   |   `;
        runtimeLabel.textContent =
          `${compileTime}Execution time: ${res.runtime.toFixed(4)} s   |   Exit code: ${res.exit_code}`;
        runtimeLabel.style.display = "block";
      } else {
        runtimeLabel.style.display = "none";
      }
    })
    .catch(err => {
      outputBox.textContent = "Error: " + err;
      outputBox.scrollTop = outputBox.scrollHeight;
    })
    .finally(() => {
      // Always hide spinner at the end
      spinner.style.display = "none";
    });
}




// ----------- 2) SAVE CURRENT CODE -----------
function saveCurrent() {
  document.getElementById("save-menu").style.display = "flex";
  refreshSaveLocationsList();
}

function openSaveMenu() {
  document.getElementById("save-menu").style.display = "flex";
  refreshSaveLocationsList();
}

function closeSaveMenu() {
  document.getElementById("save-menu").style.display = "none";
}

// New function to refresh the save locations list (folders only)
function refreshSaveLocationsList() {
  fetch("/saves")
    .then(res => res.json())
    .then(data => {
      const ul = document.getElementById("save-location-list");
      ul.innerHTML = "";
      
      // Add "Root" folder at the top
      const rootLi = document.createElement("li");
      rootLi.classList.add("folder-row");
      
      const leftDiv = document.createElement("div");
      leftDiv.className = "left";
      leftDiv.style.paddingLeft = "0px";
      
      const marker = document.createElement("span");
      marker.className = "toggle-marker";
      marker.textContent = "";
      
      const nameSpan = document.createElement("span");
      nameSpan.className = "folder-name";
      nameSpan.textContent = "Root";
      nameSpan.style.fontWeight = "600";
      
      leftDiv.appendChild(marker);
      leftDiv.appendChild(nameSpan);
      
      const actionsDiv = document.createElement("div");
      actionsDiv.className = "folder-actions";
      
      const saveBtn = document.createElement("button");
      saveBtn.textContent = "Save Here";
      saveBtn.classList.add("save-here-btn");
      saveBtn.addEventListener("click", (ev) => { 
        ev.stopPropagation(); 
        promptForFilenameAndSave(""); // empty path = root
      });
      
      actionsDiv.appendChild(saveBtn);
      rootLi.appendChild(leftDiv);
      rootLi.appendChild(actionsDiv);
      ul.appendChild(rootLi);
      
      // Defensive: ensure we have an array
      const entries = Array.isArray(data.files) ? data.files : [];
      
      // Recursive renderer for folders only (no files)
      function renderFoldersOnly(list, parentPath = "", depth = 0) {
        const rows = [];
        // Filter to folders only
        const folders = (list || []).filter(e => e && (String(e.type || "").toLowerCase() === "folder" || Array.isArray(e.contents)));
        
        // Sort for determinism
        folders.sort((a,b) => (a.name||"").localeCompare(b.name||""));
        
        // Render folders
        for (const dir of folders) {
          if (!dir || !dir.name) continue;
          if (dir.name === "deleted") continue; // ignore deleted folder
          
          const fullPath = parentPath ? `${parentPath}/${dir.name}` : dir.name;
          
          // Folder row
          const li = document.createElement("li");
          li.classList.add("folder-row");
          
          const leftDiv = document.createElement("div");
          leftDiv.className = "left";
          leftDiv.style.paddingLeft = `${depth * INDENT_PX + INDENT_PX}px`; // +INDENT_PX because root is at 0
          
          const marker = document.createElement("span");
          marker.className = "toggle-marker";
          marker.textContent = openFolders.has(fullPath) ? "v" : ">";
          
          const nameSpan = document.createElement("span");
          nameSpan.className = "folder-name";
          nameSpan.textContent = dir.name;
          nameSpan.style.fontWeight = "600";

          leftDiv.appendChild(marker);
          leftDiv.appendChild(nameSpan);
          
          const actionsDiv = document.createElement("div");
          actionsDiv.className = "folder-actions";
          
          const saveBtn = document.createElement("button");
          saveBtn.textContent = "Save Here";
          saveBtn.classList.add("save-here-btn");
          saveBtn.addEventListener("click", (ev) => { 
            ev.stopPropagation(); 
            promptForFilenameAndSave(fullPath);
          });
          
          actionsDiv.appendChild(saveBtn);
          li.appendChild(leftDiv);
          li.appendChild(actionsDiv);
          
          // Toggle open/closed when clicking the folder row (save button stops propagation)
          li.addEventListener("click", () => {
            if (openFolders.has(fullPath)) openFolders.delete(fullPath);
            else openFolders.add(fullPath);
            // re-render entire list
            refreshSaveLocationsList();
          });
          
          rows.push(li);
          
          // If open, render its contents recursively (if any)
          if (openFolders.has(fullPath) && Array.isArray(dir.contents)) {
            const childRows = renderFoldersOnly(dir.contents, fullPath, depth + 1);
            rows.push(...childRows);
          }
        }
        
        return rows;
      }
      
      // Render folders from top-level entries
      const rows = renderFoldersOnly(entries, "", 0);
      rows.forEach(r => ul.appendChild(r));
    })
    .catch(err => {
      alert("Could not fetch save locations: " + err);
    });
}

function promptForFilenameAndSave(folderPath) {
  const code = editor.getValue();
  let filename = prompt("Enter a name for your file (without extension):");
  
  if (!filename) return; // user canceled
  
  filename = filename.trim();
  if (!filename) {
    alert("Filename cannot be empty.");
    return;
  }
  
  // Add .cpp extension if not present
  if (!filename.endsWith(".cpp")) {
    filename = filename + ".cpp";
  }
  
  // Construct full path (folderPath + filename)
  const fullPath = folderPath ? `${folderPath}/${filename}` : filename;
  
  // Initial save attempt
  fetch("/save", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ filename: fullPath, code }),
  })
    .then(res => res.json())
    .then(res => {
      if (res.status === "ok") {
        alert(`Saved as ${res.filename}`);
        closeSaveMenu();
      } else if (res.status === "exists") {
        // File exists - ask for overwrite confirmation
        const shouldOverwrite = confirm(`${res.message}`);
        if (shouldOverwrite) {
          // Retry with overwrite flag
          fetch("/save", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ filename: fullPath, code, overwrite: true }),
          })
            .then(res2 => res2.json())
            .then(res2 => {
              if (res2.status === "ok") {
                alert(`Overwritten and saved as ${res2.filename}`);
                closeSaveMenu();
              } else {
                alert("Error saving: " + res2.message);
              }
            });
        }
      } else {
        alert("Error saving: " + res.message);
      }
    })
    .catch(err => {
      alert("Error: " + err);
    });
}

// ----------- 3) OPEN LOAD MENU -----------
function openLoadMenu() {
  document.getElementById("load-menu").style.display = "flex";
  refreshSavesList();
}

// top-level (place once, outside the function)
const openFolders = new Set();
const INDENT_PX = 16;

// Replace your refreshSavesList with this
function refreshSavesList() {
  fetch("/saves")
    .then(res => res.json())
    .then(data => {
      const ul = document.getElementById("load-file-list");
      ul.innerHTML = "";

      // Defensive: ensure we have an array
      const entries = Array.isArray(data.files) ? data.files : [];
      console.log("raw /saves response:", data);

      // Recursive renderer that consumes the backend structure directly
      function renderEntries(list, parentPath = "", depth = 0) {
        const rows = [];

        // Filter into folders and files for ordering
        const folders = (list || []).filter(e => e && (String(e.type || "").toLowerCase() === "folder" || Array.isArray(e.contents)));
        const files   = (list || []).filter(e => e && (String(e.type || "").toLowerCase() === "file" || (e.name && e.name.includes("."))));

        // Sort for determinism
        folders.sort((a,b) => (a.name||"").localeCompare(b.name||""));
        files.sort((a,b) => (a.name||"").localeCompare(b.name||""));

        // Render folders first
        for (const dir of folders) {
          if (!dir || !dir.name) continue;
          if (dir.name === "deleted") continue; // ignore deleted folder
          const fullPath = parentPath ? `${parentPath}/${dir.name}` : dir.name;

          // Folder row
          const li = document.createElement("li");
          li.classList.add("folder-row");

          const leftDiv = document.createElement("div");
          leftDiv.className = "left";
          leftDiv.style.paddingLeft = `${depth * INDENT_PX}px`;

          const marker = document.createElement("span");
          marker.className = "toggle-marker";
          marker.textContent = openFolders.has(fullPath) ? "v" : ">";

          const nameSpan = document.createElement("span");
          nameSpan.className = "folder-name";
          nameSpan.textContent = dir.name;
          nameSpan.style.fontWeight = "600";

          leftDiv.appendChild(marker);
          leftDiv.appendChild(nameSpan);

          const actionsDiv = document.createElement("div");
          actionsDiv.className = "file-actions";

          const renameBtn = document.createElement("button");
          renameBtn.textContent = "Rename";
          renameBtn.classList.add("file-actions"); // Add this class
          renameBtn.addEventListener("click", (ev) => { ev.stopPropagation(); renameFolder(fullPath); });

          const deleteBtn = document.createElement("button");
          deleteBtn.textContent = "Delete";
          renameBtn.classList.add("file-actions"); // Add this class
          deleteBtn.addEventListener("click", (ev) => { ev.stopPropagation(); deleteFolder(fullPath); });

          actionsDiv.appendChild(renameBtn);
          actionsDiv.appendChild(deleteBtn);

          li.appendChild(leftDiv);
          li.appendChild(actionsDiv);

          // Toggle open/closed when clicking the folder row (buttons stop propagation)
          li.addEventListener("click", () => {
            if (openFolders.has(fullPath)) openFolders.delete(fullPath);
            else openFolders.add(fullPath);
            // re-render entire list (simple and robust)
            ul.innerHTML = "";
            const newRows = renderEntries(entries, "", 0);
            newRows.forEach(r => ul.appendChild(r));
          });

          rows.push(li);

          // If open, render its contents recursively (if any)
          if (openFolders.has(fullPath) && Array.isArray(dir.contents)) {
            const childRows = renderEntries(dir.contents, fullPath, depth + 1);
            rows.push(...childRows);
          }
        }

        // Now render files at this level
        for (const file of files) {
          if (!file || !file.name) continue;
          // skip files that are under a 'deleted' path (shouldn't happen here, but safe)
          if (file.name.split("/").includes("deleted")) continue;

          const filePath = parentPath ? `${parentPath}/${file.name}` : file.name;

          const li = document.createElement("li");
          li.classList.add("file-row");

          const leftDiv = document.createElement("div");
          leftDiv.className = "left";
          leftDiv.style.paddingLeft = `${depth * INDENT_PX}px`;

          const marker = document.createElement("span");
          marker.className = "toggle-marker";
          marker.textContent = ""; // files don't have chevrons

          const fspan = document.createElement("span");
          fspan.className = "file-name";
          fspan.textContent = file.name;

          leftDiv.appendChild(marker);
          leftDiv.appendChild(fspan);

          const actionsDiv = document.createElement("div");
          actionsDiv.className = "file-actions";

          const loadBtn = document.createElement("button");
          loadBtn.textContent = "Load";
          loadBtn.addEventListener("click", (ev) => { ev.stopPropagation(); loadSavedFile(filePath); });

          const renameBtn = document.createElement("button");
          renameBtn.textContent = "Rename";
          renameBtn.classList.add("file-actions"); // Add this class
          renameBtn.addEventListener("click", (ev) => { ev.stopPropagation(); renameSavedFile(filePath); });

          const deleteBtn = document.createElement("button");
          deleteBtn.textContent = "Delete";
          renameBtn.classList.add("file-actions"); // Add this class
          deleteBtn.addEventListener("click", (ev) => { ev.stopPropagation(); deleteSavedFile(filePath); });

          actionsDiv.appendChild(loadBtn);
          actionsDiv.appendChild(renameBtn);
          actionsDiv.appendChild(deleteBtn);

          li.appendChild(leftDiv);
          li.appendChild(actionsDiv);
          rows.push(li);
        }

        return rows;
      }

      // Final render from top-level entries
      const rows = renderEntries(entries, "", 0);
      rows.forEach(r => ul.appendChild(r));
    })
    .catch(err => {
      alert("Could not fetch saves: " + err);
    });
}



function renameFolder(folderPath) {
  const newName = prompt(`Rename folder "${folderPath}" to (enter new name, no slashes):`);
  if (!newName) return;
  // implement server call as needed. Example payload:
  fetch("/rename-folder", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ old_name: folderPath, new_name: newName })
  }).then(r => r.json()).then(res => {
    if (res.status === "ok") refreshSavesList();
    else alert("Rename failed: " + (res.message || JSON.stringify(res)));
  }).catch(e => alert("Rename error: " + e));
}

function deleteFolder(folderPath) {
  if (!confirm(`Delete folder "${folderPath}" and all its contents? This cannot be undone.`)) return;
  fetch("/delete-folder", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ foldername: folderPath })
  }).then(r => r.json()).then(res => {
    if (res.status === "ok") refreshSavesList();
    else alert("Delete failed: " + (res.message || JSON.stringify(res)));
  }).catch(e => alert("Delete error: " + e));
}

// ----------- 3a) LOAD a saved file into the editor -----------
function loadSavedFile(filename) {
  fetch(`/load?filename=${encodeURIComponent(filename)}`)
    .then(res => res.json())
    .then(res => {
      if (res.status === "ok") {
        editor.setValue(res.code);
        document.getElementById("load-menu").style.display = "none";
      } else {
        alert("Error loading file: " + res.message);
      }
    })
    .catch(err => {
      alert("Error: " + err);
    });
}

// ----------- 3b) DELETE a saved file -----------
function deleteSavedFile(filename) {
  if (!confirm(`Are you sure you want to delete "${filename}"?`)) {
    return;
  }
  fetch("/delete", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ filename }),
  })
    .then(res => res.json())
    .then(res => {
      if (res.status === "ok") {
        refreshSavesList();
      } else {
        alert("Error deleting: " + res.message);
      }
    })
    .catch(err => {
      alert("Error: " + err);
    });
}

// ----------- 3c) RENAME a saved file -----------
function renameSavedFile(oldName) {
  let newName = prompt("Enter new name (without extension):", oldName.replace(/\.cpp$/, ""));
  if (!newName) return; // cancelled
  newName = newName.trim();
  if (!newName) {
    alert("Filename cannot be empty.");
    return;
  }
  if (!newName.endsWith(".cpp")) {
    newName = newName + ".cpp";
  }

  fetch("/rename", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ old_name: oldName, new_name: newName }),
  })
    .then(res => res.json())
    .then(res => {
      if (res.status === "ok") {
        refreshSavesList();
      } else {
        alert("Error renaming: " + res.message);
      }
    })
    .catch(err => {
      alert("Error: " + err);
    });
}

async function saveAutosaveFile(filename) {
  const code = editor.getValue();
  const save = async (overwrite = false) => {
    const response = await fetch("/save", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ filename, code, overwrite })
    });
    return response.json();
  };

  let result = await save();
  if (result.status === "exists" && confirm(result.message)) {
    result = await save(true);
  }
  if (result.status !== "ok") {
    throw new Error(result.message || "Unable to save autosave");
  }
  alert(`Saved as ${result.filename}`);
}

function autosaveSegment(value) {
  return String(value || "unknown")
    .trim()
    .toLowerCase()
    .replace(/[<>:"/\\|?*]/g, " ")
    .replace(/\s+/g, " ")
    .replace(/[. ]+$/g, "") || "unknown";
}

async function getCodeforcesProblemInfo(url) {
  const match = url.match(/contest\/(\d+)\/problem\/([A-Za-z0-9]+)/i)
    || url.match(/problemset\/problem\/(\d+)\/([A-Za-z0-9]+)/i);
  if (!match) throw new Error("Invalid Codeforces URL");

  const response = await fetch(
    `https://codeforces.com/api/contest.standings?contestId=${match[1]}&from=1&count=1&lang=en`
  );
  if (!response.ok) throw new Error(`Codeforces request failed (${response.status})`);
  const data = await response.json();
  if (data.status !== "OK" || !data.result?.contest) {
    throw new Error("Codeforces API error");
  }

  const contestName = String(data.result.contest.name || "");
  const lowerName = contestName.toLowerCase();
  let contestType = "unknown";
  if (lowerName.includes("global")) contestType = "global";
  else if (lowerName.includes("testing")) contestType = "testing rounds";
  else if (lowerName.includes("educational")) contestType = "educational";
  else {
    const divisions = [...contestName.matchAll(/Div\.?\s*([0-9]+)/gi)].map(match => match[1]);
    if (divisions.length) contestType = `div ${divisions.join("+")}`;
  }

  const round = contestName.match(/Round\s+(\d+)/i);
  const problem = (data.result.problems || []).find(
    item => String(item.index).toUpperCase() === match[2].toUpperCase()
  );
  let problemName = String(problem?.name || "unknown").trim();
  if (/[^\u0000-\u007F]/.test(problemName) || problemName.length < 2) {
    problemName = prompt("Enter the English problem name:", problemName) || "unknown";
  }

  return {
    contestType: autosaveSegment(contestType),
    contestNumber: autosaveSegment(round?.[1] || "unknown"),
    problemName: autosaveSegment(problemName)
  };
}

async function codeforcesSingleSave(url = "") {
  try {
    url = url || prompt("Enter Codeforces problem URL:");
    if (!url) return;
    const info = await getCodeforcesProblemInfo(url);
    await saveAutosaveFile(
      `codeforces/single problem upsolve/${info.contestType}/${info.contestNumber}/${info.problemName}.cpp`
    );
  } catch (error) {
    alert(`Autosave failed: ${error.message}`);
  }
}

async function codeforcesContestSave(url = "") {
  try {
    url = url || prompt("Enter Codeforces problem URL:");
    if (!url) return;
    const info = await getCodeforcesProblemInfo(url);
    await saveAutosaveFile(
      `codeforces/contests/${info.contestType}/${info.contestNumber}/${info.problemName}.cpp`
    );
  } catch (error) {
    alert(`Autosave failed: ${error.message}`);
  }
}

async function getAtcoderProblemInfo(url) {
  const match = url.match(/contests\/([^/]+)\/tasks\/([^/?#]+)/i);
  if (!match) throw new Error("Invalid AtCoder URL");

  const proxyUrl = `https://api.codetabs.com/v1/proxy/?quest=${encodeURIComponent(url)}`;
  const response = await fetch(proxyUrl);
  if (!response.ok) throw new Error(`AtCoder request failed (${response.status})`);
  const html = await response.text();
  const title = new DOMParser().parseFromString(html, "text/html").querySelector("title")?.textContent;
  const problemName = title?.split(/-(.+)/).slice(1).join("").trim() || match[2];
  const contest = match[1];
  const prefix = contest.substring(0, 3).toLowerCase();
  const contestTypes = { arc: "regular", abc: "beginner", ahc: "heuristic", agc: "grand" };

  return {
    contestType: contestTypes[prefix] || "unknown",
    contestNumber: contest.substring(3, 6) || "unknown",
    problemName: autosaveSegment(problemName)
  };
}

async function atcoderSave(single) {
  try {
    const url = prompt("Enter AtCoder problem URL:");
    if (!url) return;
    const info = await getAtcoderProblemInfo(url);
    const category = single ? "single problem upsolve" : "contests";
    await saveAutosaveFile(
      `atcoder/${category}/${info.contestType}/${info.contestNumber}/${info.problemName}.cpp`
    );
  } catch (error) {
    alert(`Autosave failed: ${error.message}`);
  }
}

function atcoderContestSave() {
  return atcoderSave(false);
}

function atcoderSingleSave() {
  return atcoderSave(true);
}

async function everythingSave() {
  const url = prompt("Enter the URL of the problem (Codeforces or AtCoder):");
  if (!url) return;
  const single = (prompt("Is this a single problem upsolve or contest problem? (s/c)") || "")
    .trim().toLowerCase() === "s";
  if (/codeforces\.com/i.test(url)) {
    return single ? codeforcesSingleSave(url) : codeforcesContestSave(url);
  }
  if (/atcoder\.jp/i.test(url)) {
    return single ? atcoderSingleSave(url) : atcoderContestSave(url);
  }
  alert("This is not a Codeforces or AtCoder URL.");
}

// ----------- 4) DOWNLOAD CURRENT EDITOR AS main.cpp -----------
function randRange() {
  return Math.floor(Math.random() * (999999 - 100000 + 1)) + 100000;
}

function downloadCurrentCode() {
  const code = editor.getValue();
  const blob = new Blob([code], { type: "text/plain" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `main_${randRange()}.cpp`;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}