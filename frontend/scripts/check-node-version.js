var version = process.versions.node;
var parts = version.split(".").map(Number);
var major = parts[0];
var minor = parts[1];

// Vite requires newer Node 20/22 releases, and Vitest excludes Node 21 and 23.
var supported =
  (major === 20 && minor >= 19) ||
  (major === 22 && minor >= 12) ||
  major >= 24;

if (!supported) {
  console.error(
    [
      "Unsupported Node.js version for this frontend.",
      "Detected: " + version,
      "Required: " + require("../package.json").engines.node,
      "If you are on Windows with a WSL workspace, use frontend/run-local-windows-checks.ps1",
      "or frontend/start-local-windows.ps1 from a Windows shell.",
    ].join("\n")
  );
  process.exit(1);
}
