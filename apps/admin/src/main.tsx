import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { AdminApiClient } from "@sextans/admin-api-client";
import { App } from "./App";
import "./styles.css";

const container = document.getElementById("root");
if (!container) throw new Error("root element is missing");

createRoot(container).render(
  <StrictMode>
    <App api={new AdminApiClient()} />
  </StrictMode>,
);
