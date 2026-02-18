/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        ocean: "#f5f7fb",
        land: "#e2e8f0",
        neon: "#2563eb",
        quake: "#b91c1c",
        fire: "#ea580c",
        storm: "#7c3aed"
      },
      fontFamily: {
        mono: ["JetBrains Mono", "ui-monospace", "SFMono-Regular", "monospace"]
      },
      backdropBlur: {
        war: "10px"
      }
    }
  },
  plugins: []
};
