import Mathlib

theorem corpus_typeclass_normed (x y : ℝ) : ‖x + y‖ ≤ ‖x‖ + ‖y‖ :=
  norm_add_le x y

theorem corpus_typeclass_matrix (n : ℕ) (A B : Matrix (Fin n) (Fin n) ℤ) :
    (A + B).transpose = A.transpose + B.transpose := by
  simp
