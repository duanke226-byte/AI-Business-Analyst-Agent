"""历史会话列表组件（Streamlit Custom Components v2）。

实现类似 ChatGPT 的历史会话管理：左键切换、右键弹出上下文菜单
（置顶/重命名/归档/删除）。右键菜单通过 JS 监听 contextmenu 事件实现，
用 setTriggerValue 将 {id, type} 动作回传给 Python。

约定：Python 侧只负责验证并调用 chat_db，不信任前端传来的结果。
"""

import streamlit as st

_HTML = """<div id="conversation-list"></div>"""

_CSS = """
#conversation-list {
    display: flex;
    flex-direction: column;
    gap: 2px;
}
.conv-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 7px 10px;
    border-radius: 6px;
    cursor: pointer;
    color: var(--st-text-color, #333);
    font-size: 14px;
    line-height: 1.4;
    user-select: none;
    outline: none;
}
.conv-item:hover {
    background: var(--st-secondary-background-color, rgba(128,128,128,0.1));
}
.conv-item.active {
    background: var(--st-secondary-background-color, rgba(128,128,128,0.15));
    font-weight: 600;
}
.conv-title {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    flex: 1;
}
.pin-icon {
    font-size: 11px;
    flex-shrink: 0;
}
.archived-divider {
    margin: 10px 6px 2px;
    font-size: 11px;
    font-weight: 600;
    color: var(--st-text-color, #888);
    opacity: 0.6;
    letter-spacing: 0.03em;
}
.ctx-menu {
    position: fixed;
    z-index: 99999;
    min-width: 148px;
    padding: 4px;
    background: var(--st-secondary-background-color, #fff);
    border: 1px solid var(--st-border-color, rgba(128,128,128,0.3));
    border-radius: 8px;
    box-shadow: 0 6px 24px rgba(0, 0, 0, 0.18);
}
.ctx-item {
    display: block;
    width: 100%;
    padding: 8px 12px;
    border: none;
    border-radius: 5px;
    background: transparent;
    text-align: left;
    cursor: pointer;
    font-size: 13px;
    color: var(--st-text-color, #333);
}
.ctx-item:hover {
    background: var(--st-primary-color, rgba(128,128,128,0.2));
    opacity: 0.9;
}
.ctx-item.danger {
    color: #d93025;
}
"""

_JS = """
export default function (component) {
  const { parentElement, data, setTriggerValue } = component
  const root = parentElement.querySelector("#conversation-list")
  if (!root) return

  const conversations = (data && data.conversations) || []
  const activeId = (data && data.active_id) || null

  // 每次渲染重建列表（幂等：直接用赋值而非 addEventListener 堆积）
  root.innerHTML = ""

  const menu = document.createElement("div")
  menu.className = "ctx-menu"
  menu.style.display = "none"
  root.appendChild(menu)

  function closeMenu() {
    menu.style.display = "none"
  }

  function openMenu(conv, x, y) {
    menu.innerHTML = ""
    const items = [
      { label: conv.pinned ? "取消置顶" : "置顶", type: conv.pinned ? "unpin" : "pin" },
      { label: "重命名", type: "rename" },
      { label: conv.archived ? "恢复" : "归档", type: conv.archived ? "unarchive" : "archive" },
      { label: "删除", type: "delete", danger: true },
    ]
    for (const it of items) {
      const btn = document.createElement("button")
      btn.type = "button"
      btn.className = "ctx-item" + (it.danger ? " danger" : "")
      btn.textContent = it.label
      btn.onclick = () => {
        setTriggerValue("menu_action", { id: conv.id, type: it.type })
        closeMenu()
      }
      menu.appendChild(btn)
    }
    menu.style.display = "block"

    const w = menu.offsetWidth
    const h = menu.offsetHeight
    const left = Math.max(8, Math.min(x, window.innerWidth - w - 8))
    const top = Math.max(8, Math.min(y, window.innerHeight - h - 8))
    menu.style.left = left + "px"
    menu.style.top = top + "px"
  }

  function renderItem(conv) {
    const el = document.createElement("div")
    el.className = "conv-item" +
      (conv.id === activeId ? " active" : "") +
      (conv.pinned ? " pinned" : "")
    el.tabIndex = 0

    const title = document.createElement("span")
    title.className = "conv-title"
    title.textContent = conv.title || "（未命名会话）"
    el.appendChild(title)

    if (conv.pinned) {
      const pin = document.createElement("span")
      pin.className = "pin-icon"
      pin.textContent = "📌"
      el.appendChild(pin)
    }

    el.onclick = () => {
      setTriggerValue("menu_action", { id: conv.id, type: "switch" })
    }
    el.oncontextmenu = (e) => {
      e.preventDefault()
      e.stopPropagation()
      openMenu(conv, e.clientX, e.clientY)
    }
    el.onkeydown = (e) => {
      if (e.key === "ContextMenu" || (e.shiftKey && e.key === "F10")) {
        e.preventDefault()
        const r = el.getBoundingClientRect()
        openMenu(conv, r.left + 8, r.bottom + 4)
      }
    }

    // 触屏长按作为备用入口
    let longPress = null
    el.addEventListener("touchstart", (e) => {
      longPress = setTimeout(() => {
        const t = e.touches && e.touches[0]
        if (t) openMenu(conv, t.clientX, t.clientY)
      }, 500)
    })
    el.addEventListener("touchend", () => { if (longPress) clearTimeout(longPress) })
    el.addEventListener("touchmove", () => { if (longPress) clearTimeout(longPress) })

    return el
  }

  const normal = conversations.filter((c) => !c.archived)
  const archived = conversations.filter((c) => c.archived)

  for (const conv of normal) root.appendChild(renderItem(conv))

  if (archived.length > 0) {
    const divider = document.createElement("div")
    divider.className = "archived-divider"
    divider.textContent = "已归档"
    root.appendChild(divider)
    for (const conv of archived) root.appendChild(renderItem(conv))
  }

  function onDocMousedown(e) {
    const path = e.composedPath ? e.composedPath() : []
    if (menu.style.display !== "none" && !path.includes(menu)) {
      closeMenu()
    }
  }
  function onDocKeydown(e) {
    if (e.key === "Escape") closeMenu()
  }
  document.addEventListener("mousedown", onDocMousedown)
  document.addEventListener("keydown", onDocKeydown)

  return () => {
    document.removeEventListener("mousedown", onDocMousedown)
    document.removeEventListener("keydown", onDocKeydown)
  }
}
"""

_CONVERSATION_LIST = st.components.v2.component(
    "conversation_list",
    html=_HTML,
    css=_CSS,
    js=_JS,
)


def conversation_list(conversations, active_id, key="conversation_list"):
    """渲染会话列表，返回用户触发的动作 dict（{id, type}）或 None。

    conversations 为 list[dict]，每个含 id、title、pinned、archived。
    """
    result = _CONVERSATION_LIST(
        key=key,
        data={"conversations": conversations, "active_id": active_id},
        on_menu_action_change=lambda: None,
    )
    return result.menu_action
