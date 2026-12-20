// The Python desktop demo uses CDNs. Bundle the same theme and the locked
// LiveKit SDK into the Docker dashboard so sign-in only loads local assets.
const fs = require("node:fs");

fs.mkdirSync("dist", { recursive: true });
function copy(source, target) {
  fs.copyFileSync(source, "dist/" + target);
}

const html = fs.readFileSync("../web/index.html", "utf8")
  .replace(/<!-- Material Symbols & Geist Font -->[\s\S]*?<!-- End development assets -->/,
    '<link rel="stylesheet" href="/static/tailwind.css"/>\n  <link rel="stylesheet" href="/static/fonts.css"/>')
  .replace("https://cdn.jsdelivr.net/npm/livekit-client/dist/livekit-client.umd.min.js",
    "/static/livekit-client.umd.js");
if (/<(?:script|link)\b[^>]*(?:href|src)="https?:/i.test(html)) {
  throw new Error("Remote scripts or stylesheets found in production dashboard");
}
fs.writeFileSync("dist/index.html", html);
for (const file of ["app.js", "style.css"]) copy("../web/" + file, file);

const deps = "node_modules/";
copy(deps + "livekit-client/dist/livekit-client.umd.js", "livekit-client.umd.js");
copy(deps + "material-symbols/material-symbols-outlined.woff2", "material-symbols-outlined.woff2");
copy(deps + "@fontsource-variable/geist/files/geist-latin-wght-normal.woff2", "geist.woff2");
for (const dep of ["livekit-client", "material-symbols", "@fontsource-variable/geist", "tailwindcss"]) {
  copy(deps + dep + "/LICENSE", dep.split("/").pop() + "-LICENSE.txt");
}
const icons = fs.readFileSync(deps + "material-symbols/outlined.css", "utf8");
fs.writeFileSync("dist/fonts.css", icons + '\n@font-face {font-family:Geist;font-weight:100 900;font-display:swap;src:url("./geist.woff2") format("woff2")}\n');
