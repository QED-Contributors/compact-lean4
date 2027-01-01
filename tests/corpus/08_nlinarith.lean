import Mathlib

theorem corpus_nlinarith_amgm (x y : ℝ) : 2 * x * y ≤ x ^ 2 + y ^ 2 := by
  nlinarith [sq_nonneg (x - y)]

theorem corpus_nlinarith_pos (x : ℝ) (hx : 0 < x) : 0 < x ^ 2 + x + 1 := by
  nlinarith
