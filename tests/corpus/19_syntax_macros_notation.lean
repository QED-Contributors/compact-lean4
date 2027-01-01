import Mathlib

infixl:65 " ⊕ₕ " => fun a b : ℕ => a + b + 1

macro "my_close" : tactic => `(tactic| (ring_nf; try omega))

theorem corpus_notation_macro (a b : ℕ) : a ⊕ₕ b = b ⊕ₕ a := by
  show a + b + 1 = b + a + 1
  my_close

class HasTag (α : Type*) where
  tag : α → ℕ

local instance : HasTag ℕ where
  tag n := n * 2

theorem corpus_local_inst (n : ℕ) : HasTag.tag n = n * 2 := rfl
