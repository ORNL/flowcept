// Flowcept provenance bridge for OpenCode.
//
// OpenCode has no shell-hook system; it loads JavaScript plugins. This plugin
// forwards OpenCode's lifecycle -- prompt, turn end, tool calls, errors -- to
// the `flowcept-harness hook` command, one JSON payload on stdin per event,
// which the `opencode` profile maps onto Flowcept's provenance records.
//
// Reasoning: OpenCode streams the model's reasoning as `reasoning` message
// parts. The bridge keeps the latest text of every part of the current turn
// and sends the reasoning and the response together when the session goes
// idle (turn end).
//
// Install: copy (or symlink) this file to `.opencode/plugin/flowcept.js` in a
// project, or to `~/.config/opencode/plugin/flowcept.js` for every project.
// `flowcept-harness install --harness opencode` prints the path.
//
// Environment:
//   FLOWCEPT_HARNESS_CMD   command to run (default: "flowcept-harness")
//   FLOWCEPT_HARNESS_*     every other capture knob, read by the hook itself
//
// Capture never interferes with OpenCode: payloads are queued and delivered
// in order in the background, and every failure is swallowed.

import { spawn } from "node:child_process"

const HOOK_ARGS = ["hook", "--harness", "opencode", "--profile", "opencode"]

export const FlowceptPlugin = async ({ directory }) => {
  const command = process.env.FLOWCEPT_HARNESS_CMD || "flowcept-harness"
  const sessions = new Map()
  let queue = Promise.resolve()

  const session = (id) => {
    if (!sessions.has(id)) {
      sessions.set(id, { roles: new Map(), parts: new Map(), turnOpen: false, model: undefined })
    }
    return sessions.get(id)
  }

  // Deliver payloads strictly in order: the recorder needs the prompt before
  // the turn end it closes. Nothing here is awaited by OpenCode.
  const send = (payload) => {
    const body = JSON.stringify({ directory, ...payload })
    queue = queue.then(
      () =>
        new Promise((resolve) => {
          try {
            const child = spawn(command, HOOK_ARGS, { stdio: ["pipe", "ignore", "ignore"] })
            child.on("error", () => resolve())
            child.on("close", () => resolve())
            child.stdin.on("error", () => {})
            child.stdin.end(body)
          } catch {
            resolve()
          }
        }),
    )
  }

  const turnParts = (state, type) =>
    [...state.parts.values()]
      .filter((p) => p.type === type && state.roles.get(p.messageID) === "assistant" && p.text)
      .map((p) => p.text)

  const closeTurn = (sessionID, extra = {}) => {
    const state = session(sessionID)
    if (!state.turnOpen) return
    const reasoning = turnParts(state, "reasoning")
    send({
      event: "session.idle",
      sessionID,
      model: state.model,
      response: turnParts(state, "text").join("\n") || undefined,
      reasoning: reasoning.length ? reasoning.join("\n\n") : undefined,
      ...extra,
    })
    state.turnOpen = false
    state.parts.clear()
  }

  return {
    // OpenCode is shutting down (e.g. `opencode run` finished): close any open
    // turn, end every session, and wait until all payloads are delivered so
    // nothing queued is lost when the process exits.
    dispose: async () => {
      try {
        for (const id of sessions.keys()) {
          closeTurn(id)
          send({ event: "session.deleted", sessionID: id, reason: "dispose" })
        }
        sessions.clear()
        await queue
      } catch {}
    },

    "chat.message": async (input, output) => {
      try {
        const state = session(input.sessionID)
        if (state.turnOpen) closeTurn(input.sessionID)
        if (input.model) state.model = `${input.model.providerID}/${input.model.modelID}`
        const text = (output.parts || [])
          .filter((p) => p.type === "text" && !p.synthetic)
          .map((p) => p.text)
          .join("\n")
        state.turnOpen = true
        state.parts.clear()
        send({
          event: "user.prompt",
          sessionID: input.sessionID,
          messageID: input.messageID,
          model: state.model,
          text,
        })
      } catch {}
    },

    event: async ({ event }) => {
      try {
        const props = event.properties || {}
        switch (event.type) {
          case "session.created":
            send({ event: "session.created", sessionID: props.info?.id || props.sessionID })
            break
          case "message.updated": {
            const info = props.info || {}
            const state = session(info.sessionID)
            state.roles.set(info.id, info.role)
            if (info.role === "assistant" && info.modelID) state.model = `${info.providerID}/${info.modelID}`
            break
          }
          case "message.part.updated": {
            const part = props.part || {}
            if (part.type === "text" || part.type === "reasoning") {
              session(part.sessionID).parts.set(part.id, {
                type: part.type,
                messageID: part.messageID,
                text: part.text,
              })
            }
            break
          }
          case "session.idle":
            closeTurn(props.sessionID)
            break
          case "session.error": {
            const err = props.error
            const message = err?.data?.message || err?.name || "session error"
            if (props.sessionID) closeTurn(props.sessionID, { error: message })
            break
          }
          case "session.deleted":
            send({ event: "session.deleted", sessionID: props.info?.id || props.sessionID })
            sessions.delete(props.info?.id || props.sessionID)
            break
          case "session.compacted":
            send({ event: "session.compacted", sessionID: props.sessionID })
            break
        }
      } catch {}
    },

    "tool.execute.before": async (input, output) => {
      try {
        send({ event: "tool.execute.before", sessionID: input.sessionID, tool: input.tool, callID: input.callID, args: output.args })
      } catch {}
    },

    "tool.execute.after": async (input, output) => {
      try {
        send({
          event: "tool.execute.after",
          sessionID: input.sessionID,
          tool: input.tool,
          callID: input.callID,
          args: input.args,
          output: output.output,
        })
      } catch {}
    },
  }
}
