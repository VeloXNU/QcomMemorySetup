/** @file
  QcomMemorySetupDxe: Generic Qualcomm FDT DRAM discovery and GCD registration.

  Parses /memory and /reserved-memory from the first-stage bootloader FDT
  (passed via gSiliciumEntryArgHobGuid), merges adjacent DRAM banks, subtracts
  all static firmware/hardware reservations plus optional board extra-reserved
  ranges, and registers every usable low (<4 GiB) and high (>=4 GiB) DRAM span
  into the UEFI GCD memory map up to QCOM_MEMSETUP_MAX_PA (default 36-bit = 64 GiB).

  No board-specific physical address magic numbers or hardcoded DRAM ceilings.
**/

#include <Uefi.h>
#include <Library/BaseLib.h>
#include <Library/BaseMemoryLib.h>
#include <Library/DebugLib.h>
#include <Library/DxeServicesTableLib.h>
#include <Library/FdtLib.h>
#include <Library/HobLib.h>
#include <Library/MemoryAllocationLib.h>

#define MAX_RANGES        64
#define MIN_PIECE_SIZE    SIZE_16MB

#ifndef QCOM_MEMSETUP_MAX_PA_BITS
#define QCOM_MEMSETUP_MAX_PA_BITS  36
#endif

#define QCOM_MEMSETUP_MAX_PA       (1ULL << QCOM_MEMSETUP_MAX_PA_BITS)
#define QCOM_MEMSETUP_ADD_LIMIT    (32ULL * SIZE_1GB)

typedef struct {
  UINT64  Base;
  UINT64  End;       // exclusive
} QCOM_MEM_RANGE;

STATIC
UINT64
ReadCells (
  IN CONST VOID  *Data,
  IN UINT32      Cells
  )
{
  if (Cells == 2) {
    return Fdt64ToCpu (ReadUnaligned64 (Data));
  }

  return Fdt32ToCpu (ReadUnaligned32 (Data));
}

STATIC
UINT32
GetCells (
  IN CONST VOID  *Fdt,
  IN INT32       Node,
  IN CONST CHAR8 *Name,
  IN UINT32      Default
  )
{
  CONST VOID  *Prop;
  INT32       Length;

  Prop = FdtGetProp (Fdt, Node, Name, &Length);
  if ((Prop == NULL) || (Length != sizeof (UINT32))) {
    return Default;
  }

  return Fdt32ToCpu (ReadUnaligned32 (Prop));
}

STATIC
UINTN
CollectReg (
  IN     CONST VOID      *Fdt,
  IN     INT32           Node,
  IN     UINT32          AddressCells,
  IN     UINT32          SizeCells,
  IN OUT QCOM_MEM_RANGE  *Ranges,
  IN     UINTN           Count
  )
{
  CONST UINT8  *Reg;
  INT32        Length;
  UINT32       Entry;
  INT32        Offset;
  UINT64       Base;
  UINT64       Size;

  Reg = FdtGetProp (Fdt, Node, "reg", &Length);
  if (Reg == NULL) {
    return Count;
  }

  Entry = (AddressCells + SizeCells) * sizeof (UINT32);
  for (Offset = 0; (Offset + (INT32)Entry <= Length) && (Count < MAX_RANGES); Offset += Entry) {
    Base = ReadCells (Reg + Offset, AddressCells);
    Size = ReadCells (Reg + Offset + AddressCells * sizeof (UINT32), SizeCells);
    if ((Size != 0) && (Base + Size > Base)) {
      Ranges[Count].Base = Base;
      Ranges[Count].End  = Base + Size;
      Count++;
    }
  }

  return Count;
}

STATIC
UINTN
SortAndMerge (
  IN OUT QCOM_MEM_RANGE  *Ranges,
  IN     UINTN           Count
  )
{
  UINTN           I;
  UINTN           J;
  UINTN           OutCount;
  QCOM_MEM_RANGE  Tmp;

  if (Count <= 1) {
    return Count;
  }

  for (I = 1; I < Count; I++) {
    Tmp = Ranges[I];
    J   = I;
    while ((J > 0) && (Ranges[J - 1].Base > Tmp.Base)) {
      Ranges[J] = Ranges[J - 1];
      J--;
    }
    Ranges[J] = Tmp;
  }

  OutCount = 0;
  for (I = 0; I < Count; I++) {
    if ((OutCount > 0) && (Ranges[I].Base <= Ranges[OutCount - 1].End)) {
      if (Ranges[I].End > Ranges[OutCount - 1].End) {
        Ranges[OutCount - 1].End = Ranges[I].End;
      }
    } else {
      Ranges[OutCount++] = Ranges[I];
    }
  }

  return OutCount;
}

STATIC
UINTN
SubtractRange (
  IN OUT QCOM_MEM_RANGE  *Pieces,
  IN     UINTN           Count,
  IN     QCOM_MEM_RANGE  Cut
  )
{
  UINTN           Index;
  UINTN           Result;
  QCOM_MEM_RANGE  Out[MAX_RANGES];

  Result = 0;
  for (Index = 0; Index < Count; Index++) {
    if ((Cut.End <= Pieces[Index].Base) || (Cut.Base >= Pieces[Index].End)) {
      if (Result < MAX_RANGES) {
        Out[Result++] = Pieces[Index];
      }
      continue;
    }

    if ((Cut.Base > Pieces[Index].Base) && (Result < MAX_RANGES)) {
      Out[Result].Base = Pieces[Index].Base;
      Out[Result].End  = Cut.Base;
      Result++;
    }

    if ((Cut.End < Pieces[Index].End) && (Result < MAX_RANGES)) {
      Out[Result].Base = Cut.End;
      Out[Result].End  = Pieces[Index].End;
      Result++;
    }
  }

  CopyMem (Pieces, Out, Result * sizeof (QCOM_MEM_RANGE));
  return Result;
}

STATIC
VOID
RegisterPiece (
  IN     UINT64  RawBase,
  IN     UINT64  RawEnd,
  IN OUT UINT64  *Added,
  IN     CONST CHAR8  *Tag
  )
{
  EFI_STATUS  Status;
  UINT64      Base;
  UINT64      End;

  if (*Added >= QCOM_MEMSETUP_ADD_LIMIT) {
    return;
  }

  if (RawBase >= QCOM_MEMSETUP_MAX_PA) {
    return;
  }
  if (RawEnd > QCOM_MEMSETUP_MAX_PA) {
    RawEnd = QCOM_MEMSETUP_MAX_PA;
  }

  Base = ALIGN_VALUE (RawBase, SIZE_2MB);
  End  = RawEnd & ~((UINT64)SIZE_2MB - 1);
  if ((End <= Base) || (End - Base < MIN_PIECE_SIZE)) {
    return;
  }

  End = MIN (End, Base + (QCOM_MEMSETUP_ADD_LIMIT - *Added));

  Status = gDS->AddMemorySpace (
                  EfiGcdMemoryTypeSystemMemory,
                  Base,
                  End - Base,
                  EFI_MEMORY_UC | EFI_MEMORY_WC | EFI_MEMORY_WT | EFI_MEMORY_WB
                  );
  if (!EFI_ERROR (Status)) {
    Status = gDS->SetMemorySpaceAttributes (Base, End - Base, EFI_MEMORY_WB);
    if (EFI_ERROR (Status)) {
      gDS->RemoveMemorySpace (Base, End - Base);
    } else {
      *Added += End - Base;
    }
  }

  DEBUG ((DEBUG_ERROR, "QCOM_MEMSETUP: %a 0x%lx-0x%lx %r\n", Tag, Base, End - 1, Status));
}

STATIC
VOID
AddQualcommMemory (
  IN CONST VOID  *Fdt
  )
{
  EFI_STATUS                       Status;
  EFI_GCD_MEMORY_SPACE_DESCRIPTOR  *Map;
  UINTN                            MapCount;
  INT32                            Root;
  INT32                            Node;
  INT32                            Reserved;
  INT32                            Chosen;
  INT32                            Length;
  CONST CHAR8                      *Type;
  UINT32                           AddressCells;
  UINT32                           SizeCells;
  QCOM_MEM_RANGE                   Banks[MAX_RANGES];
  QCOM_MEM_RANGE                   Holes[MAX_RANGES];
  QCOM_MEM_RANGE                   Pieces[MAX_RANGES];
  QCOM_MEM_RANGE                   ReservedRanges[MAX_RANGES];
  UINTN                            BankCount;
  UINTN                            HoleCount;
  UINTN                            PieceCount;
  UINTN                            ReservedCount;
  UINTN                            Index;
  UINTN                            Other;
  UINT64                           Added;
  UINT64                           Base;
  UINT64                           End;

  Root         = FdtPathOffset (Fdt, "/");
  AddressCells = GetCells (Fdt, Root, "#address-cells", 2);
  SizeCells    = GetCells (Fdt, Root, "#size-cells", 2);

  BankCount = 0;
  for (Node = FdtFirstSubnode (Fdt, Root); Node >= 0; Node = FdtNextSubnode (Fdt, Node)) {
    Type = FdtGetProp (Fdt, Node, "device_type", &Length);
    if ((Type != NULL) && (AsciiStrCmp (Type, "memory") == 0)) {
      BankCount = CollectReg (Fdt, Node, AddressCells, SizeCells, Banks, BankCount);
    }
  }
  BankCount = SortAndMerge (Banks, BankCount);

  ReservedCount = 0;
  Reserved      = FdtPathOffset (Fdt, "/reserved-memory");
  if (Reserved >= 0) {
    UINT32  ResAddress = GetCells (Fdt, Reserved, "#address-cells", AddressCells);
    UINT32  ResSize    = GetCells (Fdt, Reserved, "#size-cells", SizeCells);

    for (Node = FdtFirstSubnode (Fdt, Reserved); Node >= 0; Node = FdtNextSubnode (Fdt, Node)) {
      ReservedCount = CollectReg (Fdt, Node, ResAddress, ResSize, ReservedRanges, ReservedCount);
    }
  }

  // Optional FDT /chosen/qcom,memsetup-extra-reserved = <u64 base, u64 size, ...>
  Chosen = FdtPathOffset (Fdt, "/chosen");
  if (Chosen >= 0) {
    CONST UINT8  *Extra;
    INT32        ExtraLen;

    Extra = FdtGetProp (Fdt, Chosen, "qcom,memsetup-extra-reserved", &ExtraLen);
    if ((Extra != NULL) && (ExtraLen >= 16)) {
      for (INT32 Off = 0; (Off + 16 <= ExtraLen) && (ReservedCount < MAX_RANGES); Off += 16) {
        UINT64  EB = Fdt64ToCpu (ReadUnaligned64 (Extra + Off));
        UINT64  ES = Fdt64ToCpu (ReadUnaligned64 (Extra + Off + 8));
        if ((ES != 0) && (EB + ES > EB)) {
          ReservedRanges[ReservedCount].Base = EB;
          ReservedRanges[ReservedCount].End  = EB + ES;
          ReservedCount++;
        }
      }
    }
  }

  ReservedCount = SortAndMerge (ReservedRanges, ReservedCount);
  DEBUG ((
    DEBUG_ERROR,
    "QCOM_MEMSETUP: FDT has %u merged DRAM banks and %u static reserved ranges (max_pa=0x%lx)\n",
    (UINT32)BankCount,
    (UINT32)ReservedCount,
    QCOM_MEMSETUP_MAX_PA
    ));

  if (BankCount == 0) {
    return;
  }

  Status = gDS->GetMemorySpaceMap (&MapCount, &Map);
  if (EFI_ERROR (Status)) {
    return;
  }

  // 1. Collect NonExistent GCD holes inside known DRAM banks (typically <4 GiB).
  HoleCount = 0;
  for (Index = 0; Index < BankCount; Index++) {
    for (Other = 0; Other < MapCount; Other++) {
      if (Map[Other].GcdMemoryType != EfiGcdMemoryTypeNonExistent) {
        continue;
      }

      Base = MAX (Banks[Index].Base, Map[Other].BaseAddress);
      End  = MIN (Banks[Index].End, Map[Other].BaseAddress + Map[Other].Length);
      if ((Base < End) && (HoleCount < MAX_RANGES)) {
        Holes[HoleCount].Base = Base;
        Holes[HoleCount].End  = End;
        HoleCount++;
      }
    }
  }

  // 2. Directly register high/untracked DRAM banks not described by GCD at all.
  Added = 0;
  for (Index = 0; Index < BankCount; Index++) {
    BOOLEAN  Known = FALSE;

    for (Other = 0; Other < MapCount; Other++) {
      if (Map[Other].GcdMemoryType == EfiGcdMemoryTypeNonExistent) {
        continue;
      }
      if ((Banks[Index].Base < Map[Other].BaseAddress + Map[Other].Length) &&
          (Map[Other].BaseAddress < Banks[Index].End)) {
        Known = TRUE;
        break;
      }
    }
    if (Known) {
      continue;
    }

    Pieces[0]  = Banks[Index];
    PieceCount = 1;
    for (Other = 0; Other < ReservedCount; Other++) {
      PieceCount = SubtractRange (Pieces, PieceCount, ReservedRanges[Other]);
    }
    for (Other = 0; Other < PieceCount; Other++) {
      RegisterPiece (Pieces[Other].Base, Pieces[Other].End, &Added, "direct");
    }
  }

  FreePool (Map);

  // 3. Register remaining low-bank GCD holes minus static reservations.
  for (Index = 0; Index < HoleCount; Index++) {
    Pieces[0]  = Holes[Index];
    PieceCount = 1;
    for (Other = 0; Other < ReservedCount; Other++) {
      PieceCount = SubtractRange (Pieces, PieceCount, ReservedRanges[Other]);
    }
    for (Other = 0; Other < PieceCount; Other++) {
      RegisterPiece (Pieces[Other].Base, Pieces[Other].End, &Added, "hole");
    }
  }

  DEBUG ((DEBUG_ERROR, "QCOM_MEMSETUP: added 0x%lx bytes (%lu MiB) to GCD\n", Added, Added >> 20));
}

EFI_STATUS
EFIAPI
QcomMemorySetupDxeEntry (
  IN EFI_HANDLE        ImageHandle,
  IN EFI_SYSTEM_TABLE  *SystemTable
  )
{
  EFI_HOB_GUID_TYPE  *Hob;
  UINT64             Dtb;

  Hob = GetFirstGuidHob (&gSiliciumEntryArgHobGuid);
  if (Hob == NULL) {
    DEBUG ((DEBUG_ERROR, "QCOM_MEMSETUP: no entry argument HOB\n"));
    return EFI_SUCCESS;
  }

  Dtb = *(UINT64 *)GET_GUID_HOB_DATA (Hob);
  if ((Dtb == 0) || ((Dtb & 3) != 0) || (FdtCheckHeader ((VOID *)(UINTN)Dtb) != 0)) {
    DEBUG ((DEBUG_ERROR, "QCOM_MEMSETUP: x0 0x%lx is not a valid FDT\n", Dtb));
    return EFI_SUCCESS;
  }

  AddQualcommMemory ((VOID *)(UINTN)Dtb);
  return EFI_SUCCESS;
}
