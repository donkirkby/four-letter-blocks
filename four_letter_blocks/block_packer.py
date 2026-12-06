import math
import typing
from collections import defaultdict, Counter
from copy import deepcopy
from functools import cache
from random import shuffle

import numpy as np
from scipy.ndimage import label  # type: ignore

from four_letter_blocks.block import shape_rotations, normalize_coordinates, Block
from four_letter_blocks.square import Square


class BlockPacker:
    """ Scenarios we use this for:
    * Packing a set of two different size puzzles, shape counts are given,
      black squares can be freely placed.
    * Packing a puzzle with max shape counts.
    * Packing a puzzle grid with exact shape counts (sum of max counts = space).
    """
    UNUSED = 0
    GAP = 1
    BLOCK_CHARS = {i: ((i == 0 and '.') or
                       (i == 1 and '#') or
                       (i < 29 and chr(i + 63)) or  # The first block is A.
                       (i < 63 and chr(i + 64)) or  # Backslash breaks copy/paste.
                       (chr(i - 16)))  # Extra chars: mostly digits
                   for i in range(79)}
    CHAR_BLOCKS = {c: i for i, c in BLOCK_CHARS.items()}
    def __init__(self,
                 width=0,
                 height=0,
                 tries=-1,
                 min_tries=-1,
                 start_text: str | None = None,
                 start_state: np.ndarray | None = None,
                 split_row=0):
        """ Create an instance of BlockPacker.

        :param width: Width of the grid to pack
        :param height: Height of the grid to pack
        :param tries: Maximum number of cycles to try finding a block that will
            fit
        :param min_tries: Minimum number of cycles to try finding a block that
            will fit
        :param start_text: Text grid to start filling from
        :param start_state: Initial grid state to start filling from
        :param split_row: Index of the first row of the second section, when you
            don't want any blocks to cross between two sections
        """
        self.state: np.ndarray | None
        if start_state is not None:
            self.height, self.width = start_state.shape
            self.state = start_state
        elif start_text is None:
            self.width = width
            self.height = height
            self.state = np.zeros((height, width), np.uint8)
        else:
            self.width = width
            self.height = height
            self.load_start_text(start_text)
        self.split_row = split_row
        self.force_fours = False
        self.tries = tries
        self.stop_tries = 0
        if 0 <= min_tries < tries:
            self.stop_tries = tries - min_tries
        self.is_tracing = False

        # True if slots should be filled in random order, otherwise False if
        # slots should be filled from top to bottom.
        self.are_slots_shuffled = False

        # True if self.state should be set, even with a partial filling
        self.are_partials_saved = False

        # Number of blocks of each shape that you would like to use, but other
        # counts are allowed
        self.target_shape_counts: Counter[str] | None = None

        # Exact number of blocks of each shape that you must have in the packing.
        self.required_shape_counts: Counter[str] | None = None

        self.extra_gaps = -1
        self.fewest_unused: int | None = None
        self.slot_coverage = self.state
        self.max_singles = 0

    def load_start_text(self, start_text) -> None:
        start_text = start_text.replace('?', '.')
        lines = start_text.splitlines()
        if not (self.width or self.height):
            self.height = len(lines)
            self.width = self.height and len(lines[0])
        self.state = np.zeros((self.height, self.width), np.uint8)
        assert self.state is not None
        for row, line in enumerate(lines[:self.height]):
            for col, char in enumerate(line[:self.width]):
                self.state[row, col] = self.CHAR_BLOCKS[char]

    @property
    def min_tries(self) -> int:
        return self.tries - self.stop_tries

    @property
    def positions(self):
        """ Positions and rotations of each shape in the packed grid.

        :return: {shape: [(x, y, rotation)]} (Excludes blocks that don't have
        four letters.)
        """
        assert self.state is not None
        result = defaultdict(list)
        if self.state.size == 0:
            return result

        shape_map = shape_rotations()
        max_block = int(np.max(self.state))
        for block in range(2, max_block+1):
            # convert row, col to x, y
            # noinspection PyTypeChecker
            y_coordinates, x_coordinates = np.nonzero(self.state == block)
            coordinates = list(zip(x_coordinates, y_coordinates))
            if not coordinates:
                continue
            norm_coordinates = normalize_coordinates(coordinates)  # type: ignore
            shape_name, rotation = shape_map.get(norm_coordinates, (None, None))
            if shape_name is not None:
                result[shape_name].append((min(x_coordinates),
                                           min(y_coordinates),
                                           rotation))
        return result

    @property
    def rotated_positions(self):
        rotated_positions = defaultdict(list)
        for shape, shape_positions in self.positions.items():
            for x, y, rotation in shape_positions:
                if shape == 'O':
                    rotated_shape = shape
                else:
                    rotated_shape = f'{shape}{rotation}'
                rotated_positions[rotated_shape].append((x, y))
        return rotated_positions

    @property
    def packed_shape_counts(self) -> Counter[str]:
        shape_counts: Counter[str] = Counter()
        for shape, shape_positions in self.positions.items():
            for x, y, rotation in shape_positions:
                if shape == 'O':
                    counted_shape = shape
                else:
                    counted_shape = f'{shape}{rotation}'
                shape_counts[counted_shape] += 1
        return shape_counts

    @property
    def is_full(self):
        if self.state is None:
            return False
        # noinspection PyUnresolvedReferences
        return not (self.state == 0).any()

    @property
    def unused_count(self):
        return int(np.count_nonzero(self.state == BlockPacker.UNUSED))

    def calculate_max_shape_counts(self):
        """ Calculate how many of each shape and rotation should be packed.

        This tries to get a roughly even number of each shape, plus a few extras
        to make packing more flexible.
        """
        # noinspection PyUnresolvedReferences
        block_count = (self.state == 0).sum() // 4
        block_count += 7  # Add flexibility to make packing easier.
        return self.calculate_target_shape_counts(block_count)

    @staticmethod
    def calculate_target_shape_counts(block_count: int):
        multiplier = {'O': 4, 'S': 2, 'Z': 2, 'I': 2}
        shape_names = Block.shape_rotation_names()
        return Counter({
            shape: math.ceil(multiplier.get(shape[0], 1) * block_count / 28)
            for shape in shape_names})

    def find_slots(
            self,
            shape_counts: typing.Counter[str] | None = None) -> dict[str, np.ndarray]:
        """ Find slots where each shape rotation can fit.

        If you allow rotations, you have to combine the slots for each rotation.
        Any spaces that are already filled have coverage 255.
        :param shape_counts: shapes that we're trying to pack.
        :return: {shape: bitmap}
        """
        if self.state is None:
            raise RuntimeError('Cannot find slots with invalid state.')

        # Track spaces that are already filled, or how many slots cover them.
        non_gaps = self.state.astype(bool)
        if self.extra_gaps < 0:
            if shape_counts is None:
                self.extra_gaps = 0
            else:
                gap_count = self.width * self.height - non_gaps.sum()
                needed_gaps = sum(shape_counts.values()) * 4
                self.extra_gaps = max(0, gap_count - needed_gaps)
        slot_coverage = non_gaps.astype(np.uint8) * 255
        include_singles = self.max_singles > 0
        all_masks = build_masks(self.width, self.height, include_singles)
        shape_heights = get_shape_heights(include_singles)
        slots = {}
        padded = np.pad(non_gaps, (0, 3), constant_values=1)
        for shape, masks in all_masks.items():
            collisions = np.logical_and(masks, padded)
            colliding_positions = np.any(collisions, axis=(2, 3))

            # Check for rows that cross the split row.
            shape_height = shape_heights[shape]
            crossing_positions = np.zeros_like(colliding_positions)
            crossing_positions[
                self.split_row-shape_height+1:self.split_row, :] = True

            open_slots = np.logical_not(np.logical_or(colliding_positions,
                                                      crossing_positions))

            if not self.force_fours:
                usable_slots = open_slots
            else:
                gaps = np.logical_not(np.logical_or(masks, padded))
                structure = np.zeros((3, 3, 3, 3), bool)
                structure[1, 1, :, :] = [[0, 1, 0],
                                         [1, 1, 1],
                                         [0, 1, 0]]
                labelled = label(gaps, structure=structure)
                assert not isinstance(labelled, int)
                gap_groups, group_count = labelled
                bin_counts = np.bincount(gap_groups.flatten())
                uneven_groups, = np.nonzero(bin_counts % 4)
                if uneven_groups.size and uneven_groups[0] == 0:
                    uneven_groups = uneven_groups[1:]
                is_uneven = np.isin(gap_groups, uneven_groups)
                has_even = np.logical_not(np.any(is_uneven, axis=(2, 3)))

                usable_slots = np.logical_and(open_slots, has_even)
            usable_masks = masks[usable_slots]
            shape_coverage = usable_masks[:, :self.height, :self.width].sum(
                axis=0, dtype=np.uint8)
            slot_coverage += shape_coverage
            slots[shape] = usable_slots
        self.slot_coverage = slot_coverage
        if self.max_singles > 0:
            single_option_count = self.max_singles * 2
            indexes = np.argpartition(slot_coverage, single_option_count, None)
            rows, cols = slot_coverage.shape
            best_single_slots = np.zeros_like(slots['X'])
            for i in indexes[:single_option_count]:
                row = i // cols
                col = i % cols
                best_single_slots[row, col] = True
            slots['X'] = best_single_slots

        # noinspection PyTypeChecker
        uncovered: np.ndarray = self.slot_coverage == 0
        uncovered_count = uncovered.sum()
        if self.are_partials_saved or uncovered_count <= self.extra_gaps:
            return slots

        # Some unfilled spaces weren't covered by any usable slots, return empty.
        return {}

    def display(self, state: np.ndarray | None = None) -> str:
        if state is None:
            state = self.state
        assert state is not None
        if state.size == 0:
            return ''
        last_block = np.amax(state)
        if last_block not in self.BLOCK_CHARS:
            raise RuntimeError('Too many blocks for text display.')

        return '\n'.join(
            ''.join(self.BLOCK_CHARS[c]
                    for c in row)
            for row in state)

    def sort_blocks(self,
                    block_nums: typing.Sequence[int] | None = None) -> None:
        if block_nums is None:
            block_nums = range(2, 256)
        block_nums_iter = iter(block_nums)
        assert self.state is not None
        shape = self.state.shape
        state = np.zeros(shape, np.uint8)
        gap_spaces = self.state == 1
        state += gap_spaces
        for row in range(shape[0]):
            for col in range(shape[1]):
                new_block = state[row, col]
                if new_block != 0:
                    # already filled as part of a block
                    continue
                old_block = self.state[row, col]
                if old_block <= 1:
                    # gap or space
                    continue
                # noinspection PyUnresolvedReferences
                block_spaces = (self.state == old_block).astype(np.uint8)
                next_block = next(block_nums_iter)
                state += next_block * block_spaces
        self.state = state

    def create_blocks(self) -> typing.Iterable[Block]:
        assert self.state is not None
        max_block = np.max(self.state)
        for block_num in range(2, max_block + 1):
            try:
                block = self.create_block(block_num)
            except ValueError:
                continue
            yield block

    def create_blocks_with_block_num(self) -> typing.Iterable[
            typing.Tuple[int, Block]]:
        assert self.state is not None
        max_block = np.max(self.state)
        for block_num in range(2, max_block + 1):
            try:
                block = self.create_block(block_num)
            except ValueError:
                continue
            yield block_num, block

    def create_block(self, block_num) -> Block:
        coordinates = np.column_stack(np.nonzero(
            self.state == block_num))  # type: ignore
        if coordinates.size == 0:
            raise ValueError(f'No blocks have value {block_num}.')
        squares = []
        for row, col in coordinates:
            square = Square('X')
            square.x = col
            square.y = row
            squares.append(square)
        block = Block(*squares, marker=self.BLOCK_CHARS[block_num])
        return block

    def fill(self) -> bool:
        """ Fill in the current state with the given shapes.

        Cycles through the available shapes in self.target_shape_counts or
        self.required_shape_counts, and tries them in different positions,
        looking for the fewest rows. Set the current state to a filled in copy,
        not changing the original.

        Slots with the least coverage are always filled first. If
        self.are_slots_shuffled is True, then coverage ties are broken randomly,
        otherwise ties are filled from top to bottom.

        If self.are_partials_saved is True, then we don't cycle through options,
        just make the first choice for each slot and return with self.state set.

        For self.target_shape_counts and self.required_shape_counts, disables
        rotation if any of the shapes contain a letter and rotation number. They
        are adjusted to remaining counts, if self.are_partials_saved is True. If
        both are None, then calls calculate_max_shape_counts() to set
        self.target_shape_counts.
        :return: True, if self.required_shape_counts has gone to zero, or if
            it's None and no gaps are left, otherwise False.
        """
        are_slots_shuffled = self.are_slots_shuffled
        are_partials_saved = self.are_partials_saved
        if self.tries == 0:
            self.state = None
            return False
        if self.tries > 0:
            self.tries -= 1
        best_state = None
        assert self.state is not None
        start_state = self.state
        if self.required_shape_counts is not None:
            shape_counts = self.required_shape_counts
        else:
            assert self.target_shape_counts is not None
            shape_counts = self.target_shape_counts
        if not shape_counts.total():
            # Nothing to add!
            return True
        next_block = self.find_next_block()
        fewest_rows = start_state.shape[0]+1

        slots = self.find_slots(shape_counts)
        is_rotation_allowed = all(len(shape) == 1 for shape in shape_counts)
        raw_slot_counts = {shape: shape_slots.sum()
                           for shape, shape_slots in slots.items()}
        if not is_rotation_allowed:
            slot_counts = raw_slot_counts
        else:
            slot_counts = Counter()
            for shape, slot_count in raw_slot_counts.items():
                slot_counts[shape[0]] += slot_count

        shape_scores: typing.Counter[str] = Counter()
        for shape, slot_count in slot_counts.items():
            target_count = shape_counts[shape]
            if target_count == 0:
                continue
            if slot_count == 0 and are_partials_saved:
                # Don't try shape with no slots, but don't give up, either.
                continue
            # noinspection PyTypeChecker
            shape_scores[shape] = -slot_count / target_count
        for shape, _score in shape_scores.most_common():
            if not is_rotation_allowed:
                slot_shapes = [shape]
            else:
                slot_shapes = [slot_shape
                               for slot_shape in slots.keys()
                               if slot_shape.startswith(shape)]
            old_count = shape_counts[shape]
            shape_counts[shape] = old_count - 1
            for rotated_shape in slot_shapes:
                slot_rows, slot_cols = np.nonzero(slots[rotated_shape])
                if len(slot_rows) == 0:
                    continue
                slot_indexes = list(range(len(slot_rows)))
                if are_slots_shuffled:
                    shuffle(slot_indexes)
                for slot_index in slot_indexes:
                    # noinspection PyTypeChecker
                    target_row: int = slot_rows[slot_index]
                    # noinspection PyTypeChecker
                    target_col: int = slot_cols[slot_index]

                    self.state = start_state
                    for new_state in self.place_block(rotated_shape,
                                                      target_row,
                                                      target_col,
                                                      next_block):
                        self.state = new_state
                        unused_count = int(np.count_nonzero(self.state == self.UNUSED))
                        if (self.fewest_unused is None or
                                unused_count < self.fewest_unused):
                            self.fewest_unused = int(unused_count)
                        is_filled = unused_count == 0
                        remaining_pieces_count = shape_counts.total()
                        is_finished = is_filled or remaining_pieces_count == 0
                        if self.is_tracing:
                            print(f'{unused_count} unused '
                                  f'with {self.tries} tries left, '
                                  f'finished? {is_finished}')
                            print(self.display())
                        if not is_finished:
                            if self.tries == 0:
                                return False
                            is_filled = self.fill()
                            if not is_filled:
                                continue
                        used_rows = self.count_filled_rows()
                        if used_rows < fewest_rows:
                            best_state = self.state
                            fewest_rows = used_rows
                        if 0 <= self.tries <= self.stop_tries and best_state is not None:
                            break
                        if are_partials_saved:
                            break
                    if 0 <= self.tries <= self.stop_tries and best_state is not None:
                        break
                    if are_partials_saved:
                        break
                if 0 <= self.tries <= self.stop_tries and best_state is not None:
                    break
                if are_partials_saved:
                    break
            if 0 <= self.tries <= self.stop_tries and best_state is not None:
                break
            if are_partials_saved:
                break
            shape_counts[shape] = old_count
        # if ((not is_rotation_allowed or best_state is None) and
        #         not are_partials_saved):
        #     return False
            # new_state = start_state.copy()
            # # noinspection PyUnboundLocalVariable
            # new_state[target_row, target_col] = 1  # gap
            # self.state = new_state
            # if self.fill(shape_counts, are_slots_shuffled, are_partials_saved):
            #     used_rows = self.count_filled_rows()
            #     if used_rows < fewest_rows:
            #         best_state = self.state
        if best_state is not None:
            self.state = best_state
            return True
        if not are_partials_saved:
            self.state = None
        return False

    def find_next_block(self) -> int:
        used_blocks = np.unique(self.state)  # type: ignore
        block: int
        for i, block in enumerate(used_blocks[:-1]):
            if block >= self.GAP and used_blocks[i + 1] != block + 1:
                next_block = block + 1
                break
        else:
            next_block = int(used_blocks[-1]) + 1
            if next_block == self.GAP:
                next_block += 1
            elif next_block > 255:
                raise ValueError('Maximum 254 blocks in packer.')
        return next_block

    def place_block(self,
                    shape_name: str,
                    target_row: int,
                    target_col: int,
                    block_num: int):
        """ Try to place the block at the given target

        :param shape_name: name of the shape to place. If it's a single letter,
        try all possible rotations. If it's a letter and number, only use
        the rotation given by the number
        :param target_row: row to try placing the block at
        :param target_col: column to try placing the block at (top-left)
        :param block_num: block value to place in the state
        :return: an iterator of states for each successful placement
        """
        assert self.state is not None
        start_state = self.state
        blocks = shape_coordinates()
        if len(shape_name) == 1:
            allowed_blocks = blocks[shape_name]
        else:
            assert len(shape_name) == 2
            rotation = int(shape_name[1])
            allowed_blocks = blocks[shape_name[0]][rotation:rotation + 1]
        for block in allowed_blocks:
            new_state = start_state.copy()
            start_col = target_col
            end_col = target_col + block.shape[1]
            end_row = target_row + block.shape[0]
            if target_row < self.split_row < end_row:
                continue
            target = new_state[target_row:end_row, start_col:end_col]
            if target.shape != block.shape:
                # hanging over the edge
                continue
            collisions = np.logical_and(block, target)
            if collisions.any():
                continue
            target += block_num * block
            yield new_state

    def remove_block(self, row: int, col: int) -> str:
        """ Remove a block from the current state.

        :param row: row to remove the block from
        :param col: column to remove the block from
        :return: the shape of the removed block
        :raises ValueError: if there is no block at that position"""
        assert self.state is not None
        block_num = self.state[row, col]
        if block_num <= 1:
            raise ValueError(f'No block at ({row}, {col}).')
        block = self.create_block(block_num)
        shape = block.shape
        assert shape is not None
        if shape != 'O':
            shape += str(block.shape_rotation)
        self.state[self.state == block_num] = 0

        return shape

    def count_filled_rows(self):
        filled = np.nonzero(self.state > self.GAP)
        if not filled[0].size:
            used_rows = 0
        else:
            used_rows = filled[0][-1] + 1
        return used_rows

    def random_fill(self):
        """ Randomly place pieces from shape_counts on empty spaces. """
        self.are_slots_shuffled = True
        self.are_partials_saved = False
        self.fill()

    def flip(self) -> typing.Self:
        assert self.state is not None
        flipped_state = np.copy(np.fliplr(self.state))
        flipped_packer = deepcopy(self)
        flipped_packer.state = flipped_state
        return flipped_packer


@cache
def shape_coordinates(include_singles = False) -> typing.Dict[str, typing.List[np.ndarray]]:
    coordinate_lists = defaultdict(list)
    for coordinates, (name, rotation) in shape_rotations().items():
        max_x = max(x for x, y in coordinates)
        max_y = max(y for x, y in coordinates)
        grid = np.zeros((max_y+1, max_x+1), np.uint8)
        for x, y in coordinates:
            grid[y, x] = 1
        coordinate_lists[name].append(grid)

    if include_singles:
        coordinate_lists['X'].append(np.ones((1, 1), np.uint8))

    return dict(coordinate_lists)


@cache
def build_masks(width: int,
                height: int,
                include_singles = False) -> dict[str, np.ndarray]:
    """ Build the masks for each shape in each position.

    :return: {shape_name: mask_array}, where mask_array is a four-dimensional
        array of occupied spaces with index (start_row, start_col, row, col). In
        other words, if the shape starts at (start_row, start_col), is
        (row, col) filled? (start_row, start_col) is the top-left corner of
        the shape, not the first occupied space in the top row.
    """
    all_coordinates = shape_coordinates(include_singles)
    all_masks = {}
    for shape, coordinate_list in all_coordinates.items():
        for rotation, start_mask in enumerate(coordinate_list):
            if len(coordinate_list) == 1:
                name = shape
            else:
                name = f'{shape}{rotation}'
            masks = np.zeros((height, width, height+3, width+3),
                             dtype=bool)
            mask_height, mask_width = start_mask.shape
            for row in range(height):
                for col in range(width):
                    masks[row,
                          col,
                          row:row+mask_height,
                          col:col+mask_width] = start_mask
            all_masks[name] = masks

    return all_masks


@cache
def get_shape_heights(include_singles = False) -> dict[str, int]:
    shape_heights = {}
    all_coordinates = shape_coordinates(include_singles)
    for shape_name, coordinate_list in all_coordinates.items():
        for rotation, shape in enumerate(coordinate_list):
            if len(coordinate_list) == 1:
                full_name = shape_name
            else:
                full_name = f'{shape_name}{rotation}'
            shape_heights[full_name] = shape.shape[0]
    return shape_heights
