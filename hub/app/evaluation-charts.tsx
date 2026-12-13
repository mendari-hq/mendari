// SPDX-License-Identifier: Apache-2.0
import { casesWords } from "@/lib/evaluation";
import type { AgentEvaluation } from "@/lib/registry";
import { ResultsExplorer } from "./agents/[namespace]/[name]/evaluation/results-explorer";

// Both the catalog and the versioned results page render only verified records
// from the existing evaluation response. No excluded record is sent to the charts.
export function EvaluationCharts({ evaluation, href }: { evaluation: AgentEvaluation; href?: string }) {
  if (evaluation.state !== "evaluated" || !evaluation.agent) return null;
  const synthetic = evaluation.agent.synthetic;
  return (
    <ResultsExplorer href={href} datasets={evaluation.datasets.map(dataset => ({
      name: dataset.name,
      source: casesWords(dataset, synthetic),
      size: dataset.n,
      critical: dataset.critical,
      series: dataset.configurations.filter(row => row.signed.verified)
        .map(({ id, label, figures, rerun, claimed }) => ({ id, label, figures, rerun, failed: claimed.failed_cases })),
    }))} />
  );
}
