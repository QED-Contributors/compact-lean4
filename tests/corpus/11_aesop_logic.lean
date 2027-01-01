import Mathlib

theorem corpus_aesop_prop (P Q R : Prop) (h1 : P → Q) (h2 : Q → R) (hp : P ∨ R) : R := by
  aesop

theorem corpus_aesop_exists (α : Type*) (P Q : α → Prop) (h : ∀ x, P x → Q x) (he : ∃ x, P x) :
    ∃ x, Q x := by
  aesop
