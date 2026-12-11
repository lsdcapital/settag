import { defineConfig } from "vite";

import { tanstackStart } from "@tanstack/react-start/plugin/vite";

import viteReact from "@vitejs/plugin-react";

// Prerendered to static HTML and served via Cloudflare Workers Static Assets
// with no server code at runtime. If a page ever needs a server function, drop
// the prerender block and add the Cloudflare Workers adapter instead.
const config = defineConfig({
  resolve: { tsconfigPaths: true },
  plugins: [
    tanstackStart({
      prerender: {
        enabled: true,
        crawlLinks: true,
        failOnError: true,
      },
    }),
    viteReact(),
  ],
});

export default config;
