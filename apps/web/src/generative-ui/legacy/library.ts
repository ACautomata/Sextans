// Legacy-only OpenUI library for read-only archive replay of pre-#178 programs
// that called HtmlView. New interfaces render with generativeLibrary, which
// never registers HtmlView and never mounts free-view sandboxes.
import { createLibrary } from "@openuidev/react-lang";
import { generativeLibrary } from "../library";
import { HtmlViewComponent } from "./HtmlView";

type CreateLibraryOptions = Parameters<typeof createLibrary>[0];

export const legacyLibrary = createLibrary({
  root: generativeLibrary.root,
  components: [
    ...Object.values(generativeLibrary.components),
    HtmlViewComponent,
  ] as unknown as CreateLibraryOptions["components"],
  componentGroups: generativeLibrary.componentGroups,
  functions: Object.values(
    generativeLibrary.functions ?? {},
  ) as CreateLibraryOptions["functions"],
});
