import type { ReactNode } from "react";
import { GeneratedInterface } from "../generative-ui/GeneratedInterface";
import type { ArtifactGeneratedDisplay } from "../generative-ui/artifact-binding";

/**
 * Renders the artifact body: a generated interface bound through dataRef when
 * available, otherwise the existing fixed artifact body. While the user edits
 * the artifact, the native edit field always takes over so editing stays native.
 */
export function ArtifactDisplayBody({
  display,
  editing,
  renderNative,
}: {
  display?: ArtifactGeneratedDisplay | null;
  editing: boolean;
  renderNative: (editing: boolean) => ReactNode;
}) {
  if (editing || !display) return <>{renderNative(editing)}</>;
  return (
    <GeneratedInterface
      key={display.record.interfaceId}
      record={display.record}
      fallback={renderNative(false)}
      onContinueAsking={display.onContinueAsking}
      resolveFreeViewData={display.resolveFreeViewData}
      embedded
    />
  );
}
