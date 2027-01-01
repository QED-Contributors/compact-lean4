import Mathlib

theorem corpus_has_deriv_poly (x : ℝ) :
    HasDerivAt (fun t : ℝ => t ^ 2 + 2 * t) (2 * x + 2) x := by
  have h1 : HasDerivAt (fun t : ℝ => t ^ 2) (2 * x ^ 1) x := hasDerivAt_pow 2 x
  have h2 : HasDerivAt (fun t : ℝ => 2 * t) (2 * 1) x := (hasDerivAt_id x).const_mul 2
  have h3 := h1.add h2
  change HasDerivAt (fun t : ℝ => t ^ 2 + 2 * t) (2 * x ^ 1 + 2 * 1) x at h3
  simpa [pow_one] using h3
