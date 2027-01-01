import Mathlib

class NeverInhabited (α : Type*) where
  val : α

theorem bad_synth (x : ℕ) : NeverInhabited.val = x := rfl
