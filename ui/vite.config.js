import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// In development, proxy /api and /sim the same way nginx does in Docker.
export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/api": { target: "http://localhost:8000", rewrite: (p) => p.replace(/^\/api/, "") },
      "/sim": { target: "http://localhost:8001", rewrite: (p) => p.replace(/^\/sim/, "") },
    },
  },
});
