export const READ_ONLY_TERMINAL_LABEL = 'Read-only task log output'

type TerminalInput = Pick<HTMLTextAreaElement, 'readOnly' | 'setAttribute'>

export function configureReadOnlyTerminalInput(input: TerminalInput | null | undefined) {
  if (!input) return

  input.readOnly = true
  input.setAttribute('aria-readonly', 'true')
  input.setAttribute('aria-label', READ_ONLY_TERMINAL_LABEL)
}

export function boundTerminalAnnouncements(terminal: HTMLElement) {
  const region = terminal.querySelector('[aria-live]')
  if (!region) return

  // xterm bounds announcements by newline count. A progress bar can redraw
  // for hours without a newline; keep its announcement separate from scrollback.
  const observer = new MutationObserver(() => {
    const text = region.firstChild
    if (text instanceof Text && text.length > 16 * 1024) {
      let start = text.length - 8 * 1024
      if (/[\udc00-\udfff]/.test(text.data[start])) start--
      text.deleteData(0, start)
    }
  })
  observer.observe(region, { childList: true })
  return () => observer.disconnect()
}
