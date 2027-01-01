import Mathlib

theorem badEq : (7 : ℕ) = 8 := by rfl
theorem badType : True := Nat.zero
theorem badOmega (n : ℕ) : n < n := by omega
theorem badSimp (n : ℕ) : n + 1 = n := by simp
theorem badTC : Nonempty (Field ℕ) := ⟨inferInstance⟩
