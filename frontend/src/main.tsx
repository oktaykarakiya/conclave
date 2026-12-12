import React from "react";
import ReactDOM from "react-dom/client";

import App from "./App";
import { FeedbackProvider } from "./components/feedback";
import "./index.css";

const root = document.getElementById("root");
if (!root) throw new Error("root element missing");

ReactDOM.createRoot(root).render(
  <React.StrictMode>
    <FeedbackProvider>
      <App />
    </FeedbackProvider>
  </React.StrictMode>,
);
