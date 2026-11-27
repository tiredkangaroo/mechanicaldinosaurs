(() => {
  const dialog = document.getElementById("email-test-dialog");
  const openButton = document.getElementById("open-email-test-dialog");
  const cancelButton = document.getElementById("cancel-email-test-dialog");
  const recipientInput = document.getElementById("test_email");

  if (!dialog || !openButton || !cancelButton || !recipientInput) return;

  const openDialog = () => {
    recipientInput.required = true;
    if (!dialog.open) dialog.showModal();
    recipientInput.focus();
  };

  openButton.addEventListener("click", openDialog);
  cancelButton.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    recipientInput.required = false;
  });

  if (dialog.dataset.reopen === "true") openDialog();
})();
