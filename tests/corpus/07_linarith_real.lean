import Mathlib

theorem corpus_linarith_real (x y z : ℝ) (h1 : 2 * x + y ≤ 5) (h2 : y ≥ 3 * z) (h3 : z ≥ 1) :
    x ≤ 1 := by
  linarith

theorem corpus_linarith_rat (a b : ℚ) (h1 : a < b) (h2 : 2 * b ≤ a + 3) :
    a < 3 := by
  linarith
