import Mathlib

open Filter Topology

theorem corpus_continuous_poly : Continuous (fun x : ℝ => x ^ 2 + 3 * x + 1) := by
  fun_prop

theorem corpus_tendsto_add (f g : ℕ → ℝ) (a b : ℝ)
    (hf : Tendsto f atTop (𝓝 a)) (hg : Tendsto g atTop (𝓝 b)) :
    Tendsto (fun n => f n + g n) atTop (𝓝 (a + b)) :=
  hf.add hg
