(() => {
  "use strict";
  const dialog = document.getElementById("workflow-run-dialog");
  if (!dialog) return;
  const form = document.getElementById("workflow-run-form");
  const field = document.getElementById("run-source-field");
  const source = document.getElementById("run-source-workspace");
  const error = document.getElementById("workflow-run-error");
  const submit = document.getElementById("workflow-run-submit");
  const cancel = document.getElementById("workflow-run-cancel");
  let saving = false;
  document.querySelectorAll(".workflow-run-button").forEach(button => {
    button.addEventListener("click", () => {
      form.reset();
      form.action = "/workflows/" + button.dataset.workflowId + "/executions";
      const needsSource = button.dataset.needsSource === "true";
      field.hidden = !needsSource;
      source.disabled = !needsSource;
      source.required = needsSource;
      error.hidden = true;
      error.textContent = "";
      dialog.showModal();
    });
  });
  cancel.addEventListener("click", () => { if (!saving) dialog.close(); });
  dialog.addEventListener("cancel", event => { if (saving) event.preventDefault(); });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (saving) return;
    const payload = new URLSearchParams(new FormData(form));
    const enabled = [...form.querySelectorAll("input, button")].filter(control => !control.disabled);
    saving = true;
    enabled.forEach(control => control.disabled = true);
    error.hidden = true;
    try {
      const response = await fetch(form.action, {
        method: "POST", body: payload,
        headers: {"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
      });
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw new Error(typeof data.detail === "string" ? data.detail : "运行失败（HTTP " + response.status + "）。");
      }
      if (!response.redirected) throw new Error("未收到执行结果，请检查执行记录。");
      window.location.assign(response.url);
    } catch (err) {
      error.textContent = err instanceof TypeError ? "请求失败，请先检查执行记录。" : err.message;
      error.hidden = false;
      enabled.forEach(control => control.disabled = false);
      saving = false;
    }
  });
})();
