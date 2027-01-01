import Mathlib

theorem corpus_aesop_set (α : Type*) (A B C : Set α) (h1 : A ⊆ B) (h2 : B ⊆ C) :
    A ∩ B ⊆ C := by
  intro x hx
  aesop
