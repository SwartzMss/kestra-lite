(() => {
  const form = document.querySelector("[data-review-history]");
  const selectAll = form?.querySelector("[data-select-all]");
  if (!selectAll) return;

  const master = selectAll.querySelector("input");
  const rows = Array.from(form.querySelectorAll('input[name="review_ids"]:enabled'));
  const count = form.querySelector("[data-selection-count]");
  const disclosure = form.querySelector(".inspector-review-delete");
  const toggle = disclosure.querySelector("summary");
  const confirm = form.querySelector("[data-confirm-delete]");
  const submit = form.querySelector('button[type="submit"]');

  function update() {
    const selected = rows.filter(row => row.checked).length;
    master.checked = selected === rows.length;
    master.indeterminate = selected > 0 && selected < rows.length;
    count.textContent = selected ? `已选 ${selected} 项` : "";
    confirm.textContent = `永久删除所选的 ${selected} 份审查报告？`;
    submit.disabled = selected === 0;
    toggle.setAttribute("aria-disabled", String(submit.disabled));
    if (submit.disabled) disclosure.open = false;
  }

  selectAll.hidden = false;
  form.addEventListener("change", event => {
    if (event.target === master) {
      for (const row of rows) row.checked = master.checked;
    }
    update();
  });
  toggle.addEventListener("click", event => {
    if (submit.disabled) event.preventDefault();
  });
  window.addEventListener("pageshow", update);
  update();
})();
