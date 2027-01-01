import Mathlib

theorem corpus_omega_nat (a b c : ℕ) (h1 : a + b = 100) (h2 : b + c = 120) (h3 : a ≥ 40) :
    c ≥ 60 := by
  omega

theorem corpus_omega_int (x y : ℤ) (h1 : 3 * x - 2 * y = 7) (h2 : x + y = 9) :
    x = 5 ∧ y = 4 := by
  omega
