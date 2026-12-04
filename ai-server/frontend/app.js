function chatApp() {
  return {
    booting: true,
    authed: false,
    staff: "",
    exp: 0,
    tokenInput: "",
    loginError: "",
    loginBusy: false,
    conversations: [],
    agents: [],
    activeId: null,
    messages: [],
    draft: "",
    streaming: false,
    chatError: "",
    notice: "",
    health: null,
    listLoading: false,
    messagesLoading: false,
    sidebarOpen: window.innerWidth > 800,
    renaming: null,
    renameDraft: "",
    ingesting: false,
    controller: null,
    lastMessage: "",

    get activeConv() {
      return this.conversations.find((item) => item.id === this.activeId) || null
    },
    get selectedAgent() {
      const conv = this.activeConv
      if (!conv) return ""
      if (conv.agent_id) return conv.agent_id
      const fallback = this.agents.find((item) => item.is_default)
      return fallback ? fallback.id : ""
    },
    get expLabel() {
      if (!this.exp) return ""
      return new Date(this.exp * 1000).toLocaleString()
    },
    get healthBanner() {
      const health = this.health
      if (!health) return ""
      if (health.ollama !== "ok") return "Ollama 未就緒。請開 http://127.0.0.1:11434 ，然後再試。"
      const present = health.models_present || {}
      if (present[health.llm_model] === false) return `未有模型 ${health.llm_model}。請先 ollama pull。`
      if (health.vector_store !== "ok") return "向量庫未就緒。聊天仍然可以試，但未有文件來源。"
      return ""
    },
    get healthLevel() {
      if (!this.health || !this.healthBanner) return ""
      if (this.health.ollama !== "ok") return "bad"
      const present = this.health.models_present || {}
      if (present[this.health.llm_model] === false) return "bad"
      if (this.health.vector_store !== "ok") return "warn"
      return ""
    },

    async init() {
      document.getElementById("boot")?.remove()
      try {
        const me = await api("/api/me")
        this.staff = me.staff_name
        this.exp = me.exp
        this.authed = true
        await this.refresh()
      } catch (err) {
        this.authed = false
        if (err.code && err.code !== "unauthorized" && err.code !== "invalid") this.loginError = err.message
      } finally {
        this.booting = false
      }
    },

    async refresh() {
      this.listLoading = true
      try {
        const [agents, conversations, health] = await Promise.all([
          api("/api/agents"),
          api("/api/conversations"),
          fetch("/api/health").then((res) => res.json()),
        ])
        this.agents = agents
        this.conversations = conversations
        this.health = health
      } catch (err) {
        if (err.status === 401) {
          this.authed = false
          this.loginError = err.message
        } else {
          this.chatError = err.message
        }
      } finally {
        this.listLoading = false
      }
    },

    async checkHealth() {
      this.health = await fetch("/api/health").then((res) => res.json())
    },

    async submitLogin() {
      this.loginBusy = true
      this.loginError = ""
      try {
        const res = await fetch("/api/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ token: this.tokenInput }),
        })
        const data = await res.json().catch(() => ({}))
        if (!res.ok) {
          this.loginError = data.message || "無效 key"
          return
        }
        this.tokenInput = ""
        this.staff = data.staff_name
        this.exp = data.exp
        this.authed = true
        await this.refresh()
      } finally {
        this.loginBusy = false
      }
    },

    async logout() {
      await fetch("/api/logout", { method: "POST" })
      this.authed = false
      this.staff = ""
      this.exp = 0
      this.conversations = []
      this.messages = []
      this.activeId = null
      this.chatError = ""
      this.notice = ""
    },

    async createConv() {
      const row = await api("/api/conversations", { method: "POST", body: "{}" })
      this.conversations.unshift(row)
      await this.openConv(row.id)
    },

    async openConv(id) {
      this.activeId = id
      this.chatError = ""
      this.messagesLoading = true
      if (window.innerWidth <= 800) this.sidebarOpen = false
      try {
        this.messages = await api(`/api/conversations/${id}/messages`)
      } catch (err) {
        if (err.status === 401) {
          this.authed = false
          this.loginError = err.message
        } else {
          this.chatError = err.message
        }
      } finally {
        this.messagesLoading = false
        this.scroll()
      }
    },

    startRename(conv) {
      this.renaming = conv.id
      this.renameDraft = conv.title
    },

    async commitRename(conv) {
      if (this.renaming !== conv.id) return
      const title = this.renameDraft.trim()
      this.renaming = null
      if (!title || title === conv.title) return
      const row = await api(`/api/conversations/${conv.id}`, {
        method: "PATCH",
        body: JSON.stringify({ title }),
      })
      conv.title = row.title
    },

    async removeConv(conv) {
      if (!confirm("刪除呢個對話？")) return
      await api(`/api/conversations/${conv.id}`, { method: "DELETE" })
      this.conversations = this.conversations.filter((item) => item.id !== conv.id)
      if (this.activeId === conv.id) {
        this.activeId = null
        this.messages = []
      }
    },

    async setAgent(id) {
      if (!this.activeId || !id) return
      const conv = this.activeConv
      if (conv && conv.agent_id === id) return
      const row = await api(`/api/conversations/${this.activeId}`, {
        method: "PATCH",
        body: JSON.stringify({ agent_id: id }),
      })
      if (conv) conv.agent_id = row.agent_id
    },

    async ingest() {
      this.ingesting = true
      this.chatError = ""
      this.notice = ""
      try {
        const res = await api("/api/ingest", { method: "POST" })
        const warn = (res.warnings || []).join(" ")
        const mode =
          res.mode === "skipped"
            ? "冇變動"
            : res.mode === "full"
              ? "完整重建"
              : `增量 +${res.added || 0} ~${res.changed || 0} -${res.removed || 0}`
        this.notice =
          `索引完成（${mode}）：PDF ${res.pdfs}，Excel ${res.excels}（${res.excel_rows || 0} 行），` +
          `文字檔 ${res.texts || 0}，chunks ${res.chunks}` +
          (warn ? "。" + warn : "")
        await this.checkHealth()
      } catch (err) {
        if (err.status === 401) {
          this.authed = false
          this.loginError = err.message
          return
        }
        this.chatError = err.message
      } finally {
        this.ingesting = false
      }
    },

    onKey(event) {
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault()
        this.send()
      }
    },

    async send() {
      const text = this.draft.trim()
      if (!text || this.streaming || !this.activeId) return
      this.draft = ""
      this.chatError = ""
      this.lastMessage = text
      const conv = this.activeConv
      if (conv && (!conv.title || conv.title === "新對話")) conv.title = text.replace(/\s+/g, " ").slice(0, 24)
      let bot = { id: "a-" + Date.now(), role: "assistant", content: "", thinking: "", sources: [], pending: true, note: "" }
      this.messages.push({ id: "u-" + Date.now(), role: "user", content: text, sources: [] }, bot)
      // 攞返 reactive 版（Alpine Proxy）。直接改 raw bot 物件，Alpine 唔會 re-render，DOM 唔會更新。
      bot = this.messages[this.messages.length - 1]
      this.streaming = true
      this.controller = new AbortController()
      this.scroll()
      try {
        const res = await fetch("/api/chat", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ conversation_id: this.activeId, message: text }),
          signal: this.controller.signal,
        })
        if (res.status === 401) {
          const data = await res.json().catch(() => ({}))
          this.authed = false
          this.loginError = data.message || "請再貼 key"
          return
        }
        if (!res.ok || !res.body) {
          const data = await res.json().catch(() => ({}))
          throw new Error(data.message || "聊天失敗")
        }
        await readSSE(res, (event, data) => {
          if (event === "token") bot.content += data.text || ""
          else if (event === "thinking") bot.thinking = (bot.thinking + (data.text || "")).slice(-4000)
          else if (event === "sources") bot.sources = data.sources || []
          else if (event === "status") bot.note = data.text || ""
          else if (event === "error") this.chatError = data.message || "聊天出錯"
          else if (event === "done" && data.title && conv) conv.title = data.title
          this.scroll()
        })
      } catch (err) {
        if (err.name !== "AbortError") this.chatError = err.message || "聊天失敗"
        else bot.note = "已停止"
      } finally {
        bot.pending = false
        if (!bot.content && !(bot.sources && bot.sources.length) && !bot.thinking) {
          this.messages = this.messages.filter((item) => item !== bot)
        }
        this.streaming = false
        this.controller = null
        this.scroll()
      }
    },

    stop() {
      this.controller?.abort()
    },

    retry() {
      this.chatError = ""
      if (!this.draft && this.lastMessage) this.draft = this.lastMessage
      this.$nextTick(() => this.$refs.box?.focus())
    },

    scroll() {
      this.$nextTick(() => {
        const el = this.$refs.scroller
        if (el) el.scrollTop = el.scrollHeight
      })
    },
  }
}

async function api(url, opts = {}) {
  const res = await fetch(url, {
    method: opts.method || "GET",
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    body: opts.body,
  })
  if (res.status === 204) return null
  const data = await res.json().catch(() => ({}))
  if (!res.ok) {
    const err = new Error(data.message || "請求失敗")
    err.status = res.status
    err.code = data.error || ""
    throw err
  }
  return data
}

async function readSSE(response, onEvent) {
  // 逐 chunk 讀：收到一個完整 SSE event 就即刻交俾 Alpine 更新 DOM。
  // 冇 ReadableStream 嘅環境 fallback 去 res.text()。
  if (!response.body || typeof response.body.getReader !== "function") {
    const text = await response.text()
    for (const raw of text.split(/\r?\n\r?\n/)) emitSSE(raw, onEvent)
    return
  }
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ""
  while (true) {
    const { value, done } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    let match
    while ((match = /\r?\n\r?\n/.exec(buffer))) {
      const raw = buffer.slice(0, match.index)
      buffer = buffer.slice(match.index + match[0].length)
      emitSSE(raw, onEvent)
    }
  }
  buffer += decoder.decode()
  if (buffer.trim()) emitSSE(buffer, onEvent)
}

function emitSSE(raw, onEvent) {
  if (!raw.trim()) return
  let event = "message"
  const dataLines = []
  for (const line of raw.split(/\r?\n/)) {
    if (!line || line.startsWith(":")) continue
    if (line.startsWith("event:")) event = line.slice(6).trim()
    else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim())
  }
  if (!dataLines.length) return
  try {
    onEvent(event, JSON.parse(dataLines.join("\n")))
  } catch (e) {
    // 單一 event parse 失敗就跳過，唔好整冧成個 stream
  }
}
