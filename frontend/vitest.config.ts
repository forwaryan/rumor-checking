import path from "node:path";
import type { ViteUserConfig } from "vitest/config";

export default {
  resolve: {
    alias: {
      "@": path.resolve(__dirname),
    },
  },
  test: {
    environment: "node",
    include: ["lib/**/*.test.ts"],
  },
} satisfies ViteUserConfig;
