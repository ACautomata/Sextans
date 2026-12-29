import "@testing-library/jest-dom/vitest";
import { beforeAll } from "vitest";

// The pinned OpenUI runtime registers its CSS-in-JS rules into document.head
// at import time. jsdom evaluates those ~1.5k rules on every getComputedStyle
// call, making Testing Library queries an order of magnitude slower and
// pushing async Workspace tests past Vitest's 5s default timeout. jsdom does
// no layout, so drop the injected OpenUI stylesheets before each test file.
beforeAll(() => {
  for (const style of document.querySelectorAll(
    "style#openui-styles, style#openui-defaults, style[data-openui-layer-order]",
  )) {
    style.remove();
  }
});

if (!window.localStorage) {
  const store = new Map<string, string>();
  Object.defineProperty(window, "localStorage", {
    configurable: true,
    value: {
      clear: () => store.clear(),
      getItem: (key: string) => store.get(key) ?? null,
      removeItem: (key: string) => store.delete(key),
      setItem: (key: string, value: string) => store.set(key, String(value)),
    },
  });
}
