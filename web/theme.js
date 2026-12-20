const nexusTheme = {
  darkMode: "class",
  theme: {
    extend: {
      colors: {
        "primary": "#3525cd",
        "primary-container": "#4f46e5",
        "on-primary": "#ffffff",
        "surface": "#faf8ff",
        "surface-container": "#eaedff",
        "surface-container-low": "#f2f3ff",
        "surface-container-lowest": "#ffffff",
        "surface-container-high": "#e2e7ff",
        "surface-container-highest": "#dae2fd",
        "on-surface": "#131b2e",
        "on-surface-variant": "#464555",
        "secondary": "#712ae2",
      },
      fontFamily: {
        sans: ["Geist", "sans-serif"],
      }
    }
  }
};
if (typeof module !== "undefined") module.exports = nexusTheme;
else tailwind.config = nexusTheme;
