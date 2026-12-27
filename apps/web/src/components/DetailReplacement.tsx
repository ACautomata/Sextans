import { createContext, useContext, type ReactNode } from "react";

export interface DetailReplacementState {
  /** A validated review_detail interface replaces native review detail bodies. */
  reviewReplaced: boolean;
  /** A validated validation_detail interface replaces native validation detail bodies. */
  validationReplaced: boolean;
}

const DEFAULT_DETAIL_REPLACEMENT: DetailReplacementState = {
  reviewReplaced: false,
  validationReplaced: false,
};

export const DetailReplacementContext = createContext<DetailReplacementState>(
  DEFAULT_DETAIL_REPLACEMENT,
);

export function useDetailReplacement(): DetailReplacementState {
  return useContext(DetailReplacementContext);
}

export function DetailReplacementProvider({
  value,
  children,
}: {
  value: DetailReplacementState;
  children: ReactNode;
}) {
  return (
    <DetailReplacementContext.Provider value={value}>
      {children}
    </DetailReplacementContext.Provider>
  );
}
