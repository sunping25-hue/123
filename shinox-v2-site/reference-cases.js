/* Keep reference-case photos from opening, dragging, or using the image context menu. */
(() => {
  const gallery = document.querySelector("[data-ref-cases]");
  if (!gallery) return;
  const imageEvent = (event) => {
    const image = event.target.closest ? event.target.closest("img") : null;
    if (!image || !gallery.contains(image)) return;
    event.preventDefault();
  };
  gallery.addEventListener("click", imageEvent);
  gallery.addEventListener("contextmenu", imageEvent);
  gallery.addEventListener("dragstart", imageEvent);
})();
