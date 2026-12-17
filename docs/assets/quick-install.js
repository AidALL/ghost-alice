// Read the visible command, including text inside GitHub Pages syntax highlighting.
const ko = document.documentElement.lang === "ko";
const copyLabel = ko ? "설치 명령어 복사" : "Copy install command";
const showLabel = ko ? "명령 보기" : "Show command";
const success = ko ? "복사 완료 · 터미널에 붙여넣고 Enter" : "Copied. Paste the command and press Enter.";
const manual = ko ? "자동 복사 차단 · 아래 명령을 직접 복사" : "Clipboard access is blocked. Copy the command below.";

for (const heading of document.querySelectorAll("main h3")) {
  const block = heading.nextElementSibling;
  const code = block?.querySelector("pre code");
  if (!code || !/^(Windows|Linux)\b/.test(heading.textContent.trim())) continue;
  const command = code.textContent.trim();
  if (!command || command.includes("\n")) continue;
  // Keep the trailing newline added by Markdown out of manual selections too.
  code.textContent = command;

  // Markdown keeps the entire command visible when scripts are unavailable.
  let details = block;
  if (!block.matches("details")) {
    details = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = showLabel;
    block.replaceWith(details);
    details.append(summary, block);
  }
  const button = document.createElement("button");
  button.type = "button";
  button.className = "install-copy";
  button.textContent = copyLabel;
  button.setAttribute("aria-label", heading.textContent.trim() + " · " + copyLabel);
  const status = document.createElement("span");
  status.className = "copy-status";
  status.setAttribute("role", "status");
  heading.classList.add("install-heading");
  code.closest("pre").classList.add("install-snippet");
  heading.append(button, status);

  let reset;
  button.addEventListener("click", async () => {
    clearTimeout(reset);
    status.textContent = "";
    try {
      await navigator.clipboard.writeText(command);
      status.textContent = success;
      reset = setTimeout(() => { status.textContent = ""; }, 3500);
    } catch {
      details.open = true;
      const selection = window.getSelection();
      selection?.selectAllChildren(code);
      status.textContent = manual;
    }
  });
}
