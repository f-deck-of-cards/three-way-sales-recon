// Drag-and-drop for the Imports page. The page also works without JavaScript.
(function () {
  var zone = document.getElementById("dropzone");
  if (!zone) return;
  var input = document.getElementById("files");
  var list = document.getElementById("file-list");
  var patterns = JSON.parse(zone.getAttribute("data-patterns") || "{}");
  var names = { marketplace: "Marketplace", processor: "Payment processor", tax: "Tax vendor" };

  function detect(name) {
    for (var key in patterns) {
      if (new RegExp(patterns[key]).test(name)) return names[key];
    }
    return null;
  }

  function show() {
    list.innerHTML = "";
    Array.prototype.forEach.call(input.files, function (f) {
      var li = document.createElement("li");
      var src = detect(f.name);
      li.textContent = f.name + " — " + (src ? "detected: " + src : "source not recognised; pick one below");
      list.appendChild(li);
    });
  }

  ["dragenter", "dragover"].forEach(function (ev) {
    zone.addEventListener(ev, function (e) { e.preventDefault(); zone.classList.add("over"); });
  });
  ["dragleave", "drop"].forEach(function (ev) {
    zone.addEventListener(ev, function (e) { e.preventDefault(); zone.classList.remove("over"); });
  });
  zone.addEventListener("drop", function (e) {
    if (e.dataTransfer && e.dataTransfer.files.length) {
      input.files = e.dataTransfer.files;
      show();
    }
  });
  input.addEventListener("change", show);
})();
