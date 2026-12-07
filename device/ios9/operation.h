// SPDX-License-Identifier: MIT
#ifndef RESIZE_HFS_OPERATION_H
#define RESIZE_HFS_OPERATION_H
#include "data_resize.h"
#include <stdint.h>
void report_completed_history(const char *id, uint64_t recorded, uint64_t current, uint64_t provider);
int operation_command(int argc, char **argv, char **env, int mount_fd, int directory,
                      const char *legacy_id, const char *legacy_state, int legacy_active,
                      int legacy_acknowledged);
int operation_recovery_snapshot(int mount_fd, int directory, const char *plan_id,
                                struct data_snapshot *snapshot);
#endif
