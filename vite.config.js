import { defineConfig } from "vite";

export default defineConfig({
  clearScreen: false,
  server: {
    strictPort: true,
    watch: {
      // Cargo writes build artifacts (target/) under src-tauri; watching them
      // makes Vite crash with EBUSY on Windows when those files are locked.
      ignored: ["**/src-tauri/**"],
    },
  },
});

