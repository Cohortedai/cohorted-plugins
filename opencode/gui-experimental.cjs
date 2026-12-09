const { Plugin, Slot } = require("@opencode/plugin/gui");
const { createEffect, createMemo, getOwner, onCleanup, runWithOwner } = require("solid-js");

const exchangeView = {
  marker: "Cohorted.ai exact exchange (untrusted peer text)\n",
  notice: "Cohorted.ai exact exchange read. Peer text is displayed only in this chat.",
  metadataKey: "cohortedExactRead",
  label: "Exact exchange text",
  title: "Cohorted.ai exact exchange",
  description: "Untrusted peer text",
};
const participantsView = {
  marker: "Cohorted.ai workspace participants\n",
  notice: "Cohorted.ai participant tenant IDs are displayed only in this chat.",
  metadataKey: "cohortedParticipants",
  label: "Participant tenant IDs",
  title: "Cohorted.ai participants",
  description: "Full tenant IDs for this workspace",
};

function resultBody(record, view) {
  if (record.type !== "synthetic") return;
  const value = record.payload ?? record;
  if (value.metadata?.[view.metadataKey] === true && value.text === view.notice &&
      typeof value.description === "string" && value.description.startsWith(view.marker)) {
    return value.description.slice(view.marker.length);
  }
}

function latestBody(data, sessionID) {
  let latest;
  for (const record of [
    ...data.session.message.list(sessionID),
    ...data.session.pending.list(sessionID),
  ]) {
    const body = resultBody(record, exchangeView);
    if (body && (!latest || record.time.created >= latest.created)) {
      latest = { body, created: record.time.created };
    }
  }
  return latest?.body;
}

module.exports = Plugin.define({
  setup(ctx) {
    function isCurrent(session, data) {
      const active = ctx.sessions.current();
      return active?.visit === session.visit && active.key === session.key &&
        !active.pending && active.server.local && active.server.compatible &&
        active.server.connected && active.server.data === data;
    }

    let openDialog;
    function show(session, data, body, view = exchangeView) {
      if (!isCurrent(session, data)) return;
      openDialog?.close();
      openDialog = ctx.dialogs.open((dialog) => {
        if (!isCurrent(session, data)) return;
        const text = document.createElement("pre");
        text.tabIndex = 0;
        text.setAttribute("aria-label", view.label);
        text.style.whiteSpace = "pre-wrap";
        text.style.overflowWrap = "anywhere";
        text.style.userSelect = "text";
        text.textContent = body;
        const copy = ctx.ui.Button({
          children: "Copy exact text",
          onClick: () => {
            if (!isCurrent(session, data)) return;
            void ctx.system.copy(body).catch(() => {
              ctx.toast.show({ title: "Could not copy exact text", variant: "error" });
            });
          },
        });
        createEffect(() => {
          if (isCurrent(session, data)) return;
          text.textContent = "";
          dialog.close();
        });
        return ctx.ui.Dialog({
          title: view.title,
          description: view.description,
          size: "x-large",
          children: text,
          footer: copy,
        });
      });
    }

    createEffect(() => {
      const session = ctx.sessions.current();
      if (!session) return;
      const data = session.server.data;
      if (!isCurrent(session, data)) return;
      const owner = getOwner();
      const openedAt = Date.now();
      let lastInboxID;
      const unsubscribe = data.on("session.inbox.enqueued", (event) => {
        if (event.created < openedAt || event.data.sessionID !== session.id ||
            event.data.inboxID === lastInboxID) return;
        const participants = resultBody(event.data.item, participantsView);
        const body = participants ?? resultBody(event.data.item, exchangeView);
        if (!body || !isCurrent(session, data)) return;
        lastInboxID = event.data.inboxID;
        const view = participants === undefined ? exchangeView : participantsView;
        runWithOwner(owner, () => show(session, data, body, view));
      });
      onCleanup(() => {
        unsubscribe();
        openDialog?.close();
        openDialog = undefined;
      });
    });

    ctx.add(Slot, {
      at: "session.header",
      render(input) {
        const body = createMemo(() => {
          if (!input.active) return;
          const session = input.session;
          const data = session.server.data;
          if (isCurrent(session, data)) return latestBody(data, session.id);
        });
        return () => body() ? ctx.ui.Button({
          children: "Exact exchange",
          size: "small",
          variant: "ghost",
          onClick: () => {
            const session = input.session;
            const value = body();
            if (value) show(session, session.server.data, value);
          },
        }) : null;
      },
    });
  },
});
