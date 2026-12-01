#pragma once

#include <util/system/types.h>

namespace NKikimr {

struct TPDiskIoShare {
    static constexpr ui32 FullWeight = 1000;
    static constexpr bool IsValidWeight(ui32 weight) { return weight > 0 && weight <= FullWeight; }
    static constexpr const char* InvalidWeightMessage = "VDisk I/O weight must be in the range 1..1000";
    ui32 OwnerWeight = FullWeight;
    ui64 TotalWeightReduction = 0; // sum of (FullWeight - weight) over the current owners

    ui64 Scale(ui64 resource, ui64 owners, ui32 expectedSlots = 0) const {
        const ui64 slots = expectedSlots ? expectedSlots : owners;
        if (!TotalWeightReduction) {
            return resource / slots;
        }
        // Fill vacant slots at full weight. On an overfilled disk, the expected
        // population is hypothetical, so assume full-weight peers for this owner.
        const ui64 totalWeight = slots < owners
            ? (slots - 1) * FullWeight + OwnerWeight
            : slots * FullWeight - TotalWeightReduction;
        return static_cast<unsigned __int128>(resource) * OwnerWeight / totalWeight;
    }
};

} // namespace NKikimr
