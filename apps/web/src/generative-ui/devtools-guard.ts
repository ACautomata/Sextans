// Disables the upstream OpenUI devtools auto-mount before @openuidev/react-lang
// evaluates its development-only bootstrap. The flag is the same Symbol the
// upstream module reads; production builds additionally drop the bootstrap.
const AUTO_MOUNT_FLAG = Symbol.for("openui.devtools.autoMount");
const flags = globalThis as unknown as Record<symbol, unknown>;
if (!flags[AUTO_MOUNT_FLAG]) {
  flags[AUTO_MOUNT_FLAG] = true;
}
