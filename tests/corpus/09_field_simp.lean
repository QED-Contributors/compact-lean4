import Mathlib

theorem corpus_field_simp (x y : ℝ) (hx : x ≠ 0) (hy : y ≠ 0) :
    1 / x + 1 / y = (x + y) / (x * y) := by
  field_simp
  ring

theorem corpus_field_simp_sq (x : ℚ) (hx : x + 1 ≠ 0) :
    (x ^ 2 - 1) / (x + 1) = x - 1 := by
  field_simp
  ring
