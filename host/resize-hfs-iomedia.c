// SPDX-License-Identifier: MIT
// Read selected storage properties from a previously paired USB device.
#include <stdio.h>
#include <string.h>
#include <libimobiledevice/afc.h>
#include <libimobiledevice/diagnostics_relay.h>
#include <libimobiledevice/libimobiledevice.h>
#include <plist/plist.h>

static int whole_medium(idevice_t device) {
    diagnostics_relay_client_t relay = NULL;
    plist_t response = NULL;
    plist_t geometry = NULL;
    int status = 1;
    if (diagnostics_relay_client_start_service(device, &relay, "resize-hfs") != DIAGNOSTICS_RELAY_E_SUCCESS ||
        diagnostics_relay_query_ioregistry_entry(relay, NULL, "IOMedia", &response) != DIAGNOSTICS_RELAY_E_SUCCESS) {
        goto done;
    }
    plist_t entry = plist_dict_get_item(response, "IORegistry");
    if (!entry || plist_get_node_type(entry) != PLIST_DICT) goto done;
    const char *fields[] = {"Whole", "BSD Name", "BSD Unit", "Base", "Size", "Preferred Block Size", NULL};
    geometry = plist_new_dict();
    if (!geometry) goto done;
    for (const char **field = fields; *field; ++field) {
        plist_t value = plist_dict_get_item(entry, *field);
        if (value) plist_dict_set_item(geometry, *field, plist_copy(value));
    }
    status = plist_write_to_stream(geometry, stdout, PLIST_FORMAT_XML, PLIST_OPT_NONE) == PLIST_ERR_SUCCESS ? 0 : 1;
done:
    if (geometry) plist_free(geometry);
    if (response) plist_free(response);
    if (relay) {
        diagnostics_relay_goodbye(relay);
        diagnostics_relay_client_free(relay);
    }
    return status;
}

static int write_afc_storage(char **info) {
    if (!info) return 1;
    plist_t storage = plist_new_dict();
    if (!storage) return 1;
    int status = 1;
    // AFC returns alternating key/value strings followed by NULL.
    for (size_t i = 0; info[i]; i += 2) {
        const char *key = info[i], *value = info[i + 1];
        if (!value) goto done;
        if (strcmp(key, "FSTotalBytes") && strcmp(key, "FSFreeBytes") && strcmp(key, "FSBlockSize")) continue;
        size_t length = strlen(value);
        if (plist_dict_get_item(storage, key) || length == 0 || length > 20 ||
            strspn(value, "0123456789") != length ||
            (length == 20 && strcmp(value, "18446744073709551615") > 0)) goto done;
        plist_t decimal = plist_new_string(value);
        if (!decimal) goto done;
        plist_dict_set_item(storage, key, decimal);
    }
    if (plist_dict_get_size(storage) == 3 &&
        plist_write_to_stream(storage, stdout, PLIST_FORMAT_XML, PLIST_OPT_NONE) == PLIST_ERR_SUCCESS) status = 0;
done:
    plist_free(storage);
    return status;
}

static int afc_storage(idevice_t device) {
    afc_client_t client = NULL;
    char **info = NULL;
    int status = 1;
    if (afc_client_start_service(device, &client, "resize-hfs") == AFC_E_SUCCESS &&
        afc_get_device_info(client, &info) == AFC_E_SUCCESS) status = write_afc_storage(info);
    if (info) afc_dictionary_free(info);
    if (client) afc_client_free(client);
    return status;
}

int main(int argc, char **argv) {
    if (argc != 3 || argv[2][0] == '\0' ||
        (strcmp(argv[1], "--udid") && strcmp(argv[1], "--afc-storage"))) {
        fputs("Usage: resize-hfs-iomedia (--udid | --afc-storage) ID\n", stderr);
        return 2;
    }
    idevice_t device = NULL;
    if (idevice_new_with_options(&device, argv[2], IDEVICE_LOOKUP_USBMUX) != IDEVICE_E_SUCCESS) return 1;
    int status = strcmp(argv[1], "--afc-storage") == 0 ? afc_storage(device) : whole_medium(device);
    idevice_free(device);
    return status;
}
