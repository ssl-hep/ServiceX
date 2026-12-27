// The diagnosis of a failed request and the chat about it, on the request's page.
// The API is in resources/transformation/diagnosis.py.
//
// Replies come from a language model that reads text written by strangers. All text goes
// in through textContent, so none of it can become HTML.
(function () {
  const POLL_MS = 2000;
  // Once a turn has taken a minute, it may well take many more
  const SLOW_POLL_MS = 10000;
  const SLOW_AFTER_MS = 60000;

  const card = document.getElementById("diagnosis");
  const part = (name) => document.getElementById(`diagnosis-${name}`);
  const show = (name, visible) => { part(name).style.display = visible ? "" : "none"; };
  const url = card.dataset.url;

  let timer = null;
  let pendingSince = null;
  let shown = null;

  function element(tag, className, text) {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
  }

  function outcome(tool) {
    if (tool.ok) return tool.cut ? " (long, so the assistant got only a part)" : "";
    if (tool.error) return " (no answer)";
    return tool.result ? "" : " (failed)";
  }

  function toolList(tools) {
    const details = element("details", "tools", "");
    details.append(element("summary", "", `Looked up (${tools.length})`));
    const list = document.createElement("ul");
    for (const tool of tools) {
      const item = element("li", "", "");
      item.append(element("code", "", tool.name), ` ${tool.input}${outcome(tool)}`);
      if (tool.result) {
        const more = tool.characters > tool.result.length ? " ..." : "";
        item.append(element("div", "tool-result", tool.result + more));
      }
      list.append(item);
    }
    details.append(list);
    return details;
  }

  function messageNode(message) {
    const failed = message.status === "failed" ? " failed" : "";
    const node = element("div", `message ${message.role}${failed}`, "");
    node.append(element("div", "message-text", message.content));
    // An entry can also stand for a server that couldn't be used. The note says so.
    const lookups = (message.tools || []).filter((tool) => !tool.unavailable);
    if (lookups.length) node.append(toolList(lookups));
    if (message.note) node.append(element("div", "lookup-note", message.note));
    return node;
  }

  function render(diagnosis) {
    const { state, turn, messages } = diagnosis;
    // Leave the list alone unless it changed, so that an opened tool list stays open
    const key = JSON.stringify([state, messages]);
    if (key !== shown) {
      shown = key;
      const nodes = messages.map(messageNode);
      const answered = messages.some((m) => m.role === "assistant" && m.turn === turn);
      if (state === "failed" && !answered) {
        nodes.push(element("div", "message assistant failed",
          "No answer came. The assistant may be unavailable. Please try again later."));
      }
      part("messages").replaceChildren(...nodes);
    }
    show("start", state === "on_demand");
    show("pending", state === "pending");
    show("retry", diagnosis["can-retry"]);
    show("reply", diagnosis["can-reply"]);
    part("limit").textContent = diagnosis["chat-limit"] || "";
    show("limit", Boolean(diagnosis["chat-limit"]));

    clearTimeout(timer);
    if (state !== "pending") {
      pendingSince = null;
      return;
    }
    pendingSince = pendingSince || Date.now();
    const slow = Date.now() - pendingSince > SLOW_AFTER_MS;
    timer = setTimeout(refresh, slow ? SLOW_POLL_MS : POLL_MS);
  }

  function problem(text) {
    part("problem").textContent = text || "";
    show("problem", Boolean(text));
  }

  async function call(address, body) {
    const options = body === undefined ? {} : {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRFToken": card.dataset.csrfToken },
      body: JSON.stringify(body),
    };
    const response = await fetch(address, options);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error(data.message || `The server answered with ${response.status}`);
      error.status = response.status;
      throw error;
    }
    return data;
  }

  async function refresh() {
    try {
      render(await call(url));
      return true;
    } catch (error) {
      // A server that answers "no" won't change its mind. One that is away may come back.
      if (error.status && error.status < 500) {
        problem(error.message);
      } else {
        problem("ServiceX can't be reached. Trying again.");
        clearTimeout(timer);
        timer = setTimeout(async () => { if (await refresh()) problem(); }, SLOW_POLL_MS);
      }
      return false;
    }
  }

  // Ask for a turn, then show where things stand, whether it started or not
  async function start(address, body) {
    const controls = card.querySelectorAll("button, textarea");
    controls.forEach((control) => { control.disabled = true; });
    problem();
    let started = false;
    try {
      await call(address, body);
      started = true;
    } catch (error) {
      problem(error.status ? error.message : "ServiceX can't be reached. Please try again.");
    }
    pendingSince = null;
    await refresh();
    controls.forEach((control) => { control.disabled = false; });
    return started;
  }

  part("start-button").addEventListener("click", () => start(url, {}));
  part("retry").addEventListener("click", () => start(`${url}/messages`, { retry: true }));

  part("reply").addEventListener("submit", async (event) => {
    event.preventDefault();
    const box = part("text");
    const message = box.value.trim();
    if (message && await start(`${url}/messages`, { message })) {
      box.value = "";
    }
  });
  part("text").addEventListener("keydown", (event) => {
    // Shift+Enter starts a new line. While composing (say, Japanese), Enter picks a word.
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      part("reply").requestSubmit();
    }
  });

  refresh();
})();
