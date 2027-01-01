import Mathlib

namespace CompactOverlay

class Bump (α : Type) where
  bump : α → α

instance : Bump ℕ := ⟨Nat.succ⟩
macro "bump% " n:term:max : term => `(Bump.bump $n)
local notation "twoₙ" => (2 : ℕ)

@[simp] theorem bump_nat (n : ℕ) : bump% n = n + 1 := rfl
theorem result : bump% twoₙ = 3 := by simp

end CompactOverlay
